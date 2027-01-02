"""SQLite-backed incident state machine for the notification-center MVP."""

from __future__ import annotations

import json
import hashlib
import math
import os
import re
import socket
import sqlite3
import threading
import time
import urllib.parse
import uuid
from contextlib import closing, contextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Collection, Mapping, Sequence
from zoneinfo import ZoneInfo

from . import progress_receipts


SEVERITIES = ("debug", "info", "notice", "important", "critical", "emergency")
CONNECTION_TEST_EVENT = "connection.delivery_test"
OPEN_STATES = ("open", "acknowledged", "snoozed")
DELIVERABLE_STATES = ("open", "snoozed")
# An explicit consumer policy that names Matrix only is the operator decision
# for that recipient: it outranks the builtin ladder and the incident call
# chain, so a rejected Matrix step can never become a Telegram or a phone rung.
MATRIX_ONLY_POLICY_PLATFORM = "matrix"
NON_MATRIX_TRANSPORT_PLATFORMS = frozenset({"telegram", "phone", "android", "whatsapp", "vk"})
# Session links and conclusions report existing work; ACK must not hide them.
_SESSION_NOTICE_SQL = "(channel = 'telegram.main' AND (COALESCE(json_type(COALESCE(target_json, '{}'), '$.health_session'), '') = 'object' OR COALESCE(json_type(COALESCE(target_json, '{}'), '$.health_outcome'), '') = 'object'))"
RECONCILIATION_PENDING = "reconciliation_pending"


def _index_sql_signature(sql: str) -> tuple[str, ...] | None:
    """Compare only the small SQL grammar used by our two migration indexes.

    Fold unquoted ASCII tokens, not quoted values; preserve token boundaries.
    Unknown syntax is never treated as equivalent. SQLite removes IF NOT
    EXISTS from its catalog SQL, so accept either spelling of that prefix.
    """
    tokens = []
    pattern = re.compile(r"'(?:''|[^'])*'|[A-Za-z_][A-Za-z_0-9]*|[(),;]|[ \t\r\n\f\v]+")
    offset = 0
    for match in pattern.finditer(sql):
        if match.start() != offset:
            return None
        offset = match.end()
        token = match.group()
        if not token.isspace():
            tokens.append(token if token.startswith("'") else token.lower())
    if offset != len(sql):
        return None
    if tokens and tokens[-1] == ";":
        tokens.pop()
    prefix = 3 if tokens[:3] == ["create", "unique", "index"] else 2
    if tokens[:prefix] not in (["create", "index"], ["create", "unique", "index"]):
        return None
    if tokens[prefix:prefix + 3] == ["if", "not", "exists"]:
        del tokens[prefix:prefix + 3]
    return tuple(tokens)


def _ensure_migration_index(connection: Any, name: str, table: str, sql: str) -> None:
    """Preserve the exact index; replace only a legacy definition on its table.

    The caller owns the migration transaction (also for the mesh adapter).
    A failed replacement must propagate, so the enclosing transaction rolls
    back the old index rather than allowing a weakened schema to start.
    """
    expected = _index_sql_signature(sql)
    if expected is None:
        raise RuntimeError("invalid expected migration index definition")
    rows = connection.execute(
        "SELECT type, tbl_name, sql FROM sqlite_master WHERE name = ? COLLATE NOCASE",
        (name,),
    ).fetchall()
    if rows:
        if (len(rows) != 1 or rows[0]["type"] != "index"
                or str(rows[0]["tbl_name"]).lower() != table or not isinstance(rows[0]["sql"], str)):
            raise RuntimeError(f"unexpected schema object for migration index {name}")
        if _index_sql_signature(rows[0]["sql"]) == expected:
            return
        # name is a fixed internal migration identifier, not caller input.
        connection.execute(f"DROP INDEX {name}")
    connection.execute(sql)


def _store_observation(mesh: bool, sqlite_path: str | None) -> dict[str, str]:
    if mesh:
        return {"kind": "mesh", "identity": "unknown"}
    return {"kind": "sqlite", "path_sha256": hashlib.sha256((sqlite_path or "").encode()).hexdigest()}


def _is_session_notice(delivery: Mapping[str, Any]) -> bool:
    if delivery["channel"] != "telegram.main":
        return False
    try:
        target = json.loads(delivery["target_json"] or "{}")
    except (TypeError, json.JSONDecodeError):
        return False
    return isinstance(target, dict) and any(isinstance(target.get(key), dict) for key in ("health_session", "health_outcome"))


def notification_rule_source_key(source_id: Any, reason: Any) -> str:
    """Return the opaque source-specific key used by notification rules."""
    identity = [str(source_id or ""), str(reason or "")]
    return hashlib.sha256(json.dumps(identity, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def notification_rule_projection(
    incident: Mapping[str, Any],
    mute: Mapping[str, Any] | None,
    source_id: str,
    *,
    rule_key: str | None = None,
    match_mode: str = "exact",
    revision: int | None = None,
    notifications_enabled: bool | None = None,
) -> dict[str, Any]:
    """Project one rule read from bounded rows without performing I/O."""
    incident_id = str(incident.get("id") or "")
    project = str(incident.get("project") or "")
    recipient = str(incident.get("recipient") or "")
    reason = str(incident.get("dedup_key") or "")
    options: dict[str, Any] = {}
    if mute is not None:
        raw_options = mute.get("auto_ai_by_source") or "{}"
        try:
            parsed = json.loads(raw_options)
        except (TypeError, ValueError) as error:
            raise ValidationError("invalid existing auto AI rule") from error
        if not isinstance(parsed, dict):
            raise ValidationError("invalid existing auto AI rule")
        options = parsed
    return {
        "incident_id": incident_id,
        "project": project,
        "recipient": recipient,
        "dedup_key": str(rule_key or incident.get("collapse_key") or reason),
        "match_mode": str(match_mode),
        "ai_dedup_key": reason,
        "source_id": str(source_id or "")[:256],
        "notifications_enabled": (
            bool(notifications_enabled)
            if notifications_enabled is not None
            else not bool(incident.get("notifications_muted"))
        ),
        "auto_ai_enabled": options.get(notification_rule_source_key(source_id, reason), True) is not False,
        "revision": int(revision if revision is not None else (mute.get("revision") or 0) if mute is not None else 0),
    }


DEFAULT_CONSUMER_QUIET_HOURS = (
    {"start": "01:00", "end": "09:00", "timezone": "Europe/Moscow", "suppress": ["call"]},
)
HEALTH_PLAN_IDS = ("observe", "repair", "verify")
from .repair_loop import LOOP_ROUTES  # noqa: E402
# Herder pulls these jobs over /v1/repair-jobs; no push adapter calls it.
_NOT_PULLED = "d.channel NOT IN ('gptadmin.agent:health-diagnosis','gptadmin.agent:health-remediation')"
HEALTH_UPDATE_EVENT_TYPES = {
    "plans": "health.plans_attached",
    "plan_selection": "health.plan_selected",
    "remediation": "health.remediation_requested",
    "progress": "health.progress",
    "verification": "health.verification_recorded",
}
HEALTH_REMEDIATION_AGENT_JOB = "health-remediation"
HEALTH_DIAGNOSIS_AGENT_JOB = "health-diagnosis"
_HEALTH_REMEDIATION_ACTORS = {"agent-herder", "health-remediation"}
_SYNTHETIC_HEALTH_CORRELATION_PREFIX = "corr:live-health-canary:"
_CHOICE_REQUEST_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,128}$")
_CHOICE_ID_RE = re.compile(r"^[A-Za-z0-9._-]{1,64}$")
_HEALTH_REPAIR_FIRST_PLAN_IDS = frozenset({"observe", "repair", "verify"})
_HUMAN_REQUEST_CHOICE_LABEL_MAX = 80
_TASK_DECISION_CHOICE_LABEL_MAX = 256
_POLICY_STAGE_COLUMNS = (
    "consumer_id", "stage", "kind", "enabled", "target_json", "step_id", "platform", "action",
    "previous_step_id", "retry_interval_seconds", "max_repeats",
)

def _artifact_version() -> str:
    """Read the immutable release version adjacent to this source module."""
    try:
        version = (Path(__file__).resolve().parents[1] / "VERSION").read_text(encoding="utf-8").strip()
    except (OSError, UnicodeError):
        return "unknown"
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version):
        return "unknown"
    return version


_ARTIFACT_VERSION = _artifact_version()


class NotificationCenterError(Exception):
    """Base error raised by the notification-center domain layer."""


class AuthorizationError(NotificationCenterError):
    """Raised when an API token is absent, invalid, or lacks a required scope."""


class ValidationError(NotificationCenterError):
    """Raised when an event or state-transition request violates the contract."""


class IncidentModelConfigurationError(ValidationError):
    """An immutable delivery route is invalid before external admission."""


class IdempotencyConflict(ValidationError):
    """Raised for conflicting idempotency keys or stale consumer policy writes."""


def read_notification_rule_settings(connection: Any, incident_id: str) -> dict[str, Any]:
    """Read a rule with one query using an already-open connection; never initialize schema."""
    row = connection.execute(
        "SELECT i.id, i.project, i.recipient, i.dedup_key, i.collapse_key, "
        "(SELECT first.payload_json FROM events first "
        "WHERE first.incident_id=i.id ORDER BY first.created_at, first.rowid LIMIT 1) AS source_payload, "
        "(SELECT json_group_array(json_object('dedup_key', m.dedup_key, "
        "'revision', m.revision, 'auto_ai_by_source', m.auto_ai_by_source, "
        "'unmuted_at', m.unmuted_at, 'match_mode', m.match_mode)) "
        "FROM notification_mutes m WHERE m.project=i.project AND m.recipient=i.recipient) AS mute_rows "
        "FROM incidents i "
        "WHERE i.id = ?", (incident_id,),
    ).fetchone()
    if row is None:
        raise ValidationError("incident not found")
    incident = dict(row)
    mute_rows_raw = incident.pop("mute_rows") or "[]"
    try:
        mute_rows = json.loads(mute_rows_raw)
    except (TypeError, ValueError):
        mute_rows = []
    if not isinstance(mute_rows, list):
        mute_rows = []
    mutes = [item for item in mute_rows if isinstance(item, dict)]
    mute_key, match_mode = NotificationCenter._notification_mute_rule(incident)
    scope_key = str(incident.get("collapse_key") or incident["dedup_key"])
    dedup_key = str(incident["dedup_key"])
    keys = {scope_key, mute_key, dedup_key}
    revision = sum(int(item.get("revision") or 0) + 1 for item in mutes if str(item.get("dedup_key") or "") in keys)
    active = [item for item in mutes if item.get("unmuted_at") is None]
    if match_mode == "prefix":
        rule_muted = any(str(item.get("dedup_key") or "") == mute_key for item in active)
    else:
        exact_keys = {str(incident.get("collapse_key") or dedup_key), dedup_key}
        prefixes = [str(item.get("dedup_key") or "") for item in active if item.get("match_mode") == "prefix"]
        rule_muted = any(str(item.get("dedup_key") or "") in exact_keys for item in active)
        rule_muted = rule_muted or any(
            key.startswith(prefix) for key in exact_keys for prefix in prefixes
        )
    try:
        source_event = json.loads(incident.pop("source_payload") or "{}")
    except (TypeError, ValueError):
        source_event = {}
    source_id = str(source_event.get("source_id") or "") if isinstance(source_event, Mapping) else ""
    scope_mute = next((item for item in mutes if str(item.get("dedup_key") or "") == scope_key), None)
    return notification_rule_projection(
        incident,
        scope_mute,
        source_id,
        rule_key=mute_key,
        match_mode=match_mode,
        revision=revision,
        notifications_enabled=not rule_muted,
    )



class NotificationCenter:
    """Persist events, incidents, deliveries, and audit history in SQLite.

    Args:
        database_path: SQLite database location. Parent directories are created.
        tokens: Mapping from bearer token to allowed project and maximum severity.

    The class is safe for the HTTP server's worker threads. It intentionally
    implements at-least-once delivery: a claimed delivery may be retried after
    failure, while stable delivery keys prevent routine duplicate scheduling.
    """

    def __init__(
        self, database_path: Path | str, tokens: Mapping[str, Mapping[str, Any]],
        default_quiet_hours: list[Mapping[str, Any]] | None = None, *,
        task_decision_verifier: Any | None = None,
        consumer_verifier_grants: list[Mapping[str, Any]] | None = None,
        bootstrap_store: bool = True,
        require_existing_store: bool = False,
    ) -> None:
        self._STORE_TOKEN = "\x00store-internal\x00"
        """Open and initialize durable state; raises sqlite errors on storage failures."""
        self._consumer_verifier_grants = self._load_consumer_verifier_grants(consumer_verifier_grants)
        self._store_transport = str(database_path) if str(database_path).startswith("mesh:") else None
        self._health_sqlite_identity: tuple[Path, int, int] | None = None
        if str(database_path).startswith("mesh:"):
            from .mesh_store import connect
            self._connection = connect(str(database_path))
            # A writer that cannot obtain the store's write lock spins inside
            # _enter_locked while holding this connection's I/O lock and the
            # center lock, so a reader sharing the connection waits behind it.
            self._read_connection = connect(str(database_path), readonly=True)
        else:
            path = Path(database_path)
            if require_existing_store:
                before = path.stat()
                self._connection = sqlite3.connect(
                    path.as_uri() + "?mode=rw", uri=True, check_same_thread=False,
                    cached_statements=0)
                try:
                    tables = {row[0] for row in self._connection.execute(
                        "SELECT name FROM sqlite_master WHERE type = 'table'")}
                    if not {"events", "incidents", "consumers", "deliveries"}.issubset(tables):
                        raise ValueError("runtime requires an existing SQLite NoticePlace schema")
                    opened_path = Path(self._connection.execute("PRAGMA database_list").fetchone()[2])
                    info = opened_path.stat()
                    after = path.stat()
                    identity = (before.st_dev, before.st_ino)
                    if identity != (info.st_dev, info.st_ino) or identity != (after.st_dev, after.st_ino):
                        raise ValueError("active SQLite store identity changed during open")
                    self._health_sqlite_identity = (opened_path, *identity)
                except (ValueError, OSError, sqlite3.Error):
                    self._connection.close()
                    raise
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                # No statement cache: it hands one prepared statement to two
                # threads, and a request then reads another request's row.
                self._connection = sqlite3.connect(
                    path, check_same_thread=False, cached_statements=0)
            self._read_connection = self._connection
        self._connection.row_factory = sqlite3.Row
        # Test runs create many disposable SQLite databases.  WAL with NORMAL
        # synchronous mode keeps those fixtures durable enough for a process
        # crash while avoiding an fsync for every schema statement.  The
        # production default remains FULL unless the test harness opts in.
        if os.environ.get("NOTICEPLACE_TEST_FAST_DB") == "1":
            self._connection.execute("PRAGMA synchronous=NORMAL")
        self._lock = threading.RLock()
        self._tokens = {str(key): dict(value) for key, value in tokens.items()}
        # No verifier is installed by default. Task-decision creation remains
        # denied until an authenticated adapter can prove the current mandate.
        self._task_decision_verifier = task_decision_verifier
        self._task_decision_writer = object()
        self._default_quiet_hours = list(DEFAULT_CONSUMER_QUIET_HOURS) if default_quiet_hours is None else default_quiet_hours
        self._dispatcher_heartbeat = time.time()
        if bootstrap_store:
            self._initialize_schema()
            # The environment remains a bootstrap source for legacy installations.
            self._seed_health_diagnosis_policies()
            from .voice_recipient import initialize as initialize_voice_recipients
            from .incident_lifecycle import initialize
            initialize_voice_recipients(self)
            initialize(self)
            if progress_receipts.install_if_missing(self._connection):
                progress_receipts.install_marker_if_missing(self._connection)
        from .task_decisions import TaskDecisionStore
        self.task_decisions = TaskDecisionStore(self)

    def _initialize_schema(self) -> None:
        """Create the schema used for idempotency, incident state, jobs, and audit."""
        with self._lock, self._connection:
            self._connection.executescript(
                """
                PRAGMA journal_mode=WAL;
                CREATE TABLE IF NOT EXISTS push_subscriptions (
                    id TEXT PRIMARY KEY, owner TEXT NOT NULL, endpoint TEXT NOT NULL,
                    keys_json TEXT NOT NULL, created_at REAL NOT NULL, UNIQUE(owner,endpoint)
                );
                CREATE TABLE IF NOT EXISTS runtime_leases (
                    name TEXT PRIMARY KEY,
                    holder TEXT NOT NULL,
                    expires_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS events (
                    idempotency_key TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    incident_id TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    event_type TEXT,
                    producer TEXT,
                    plugin TEXT,
                    correlation_id TEXT,
                    parent_event_id TEXT,
                    parent_incident_id TEXT,
                    peer_ip TEXT,
                    source_ip TEXT,
                    proxy_ip TEXT,
                    forwarded_for TEXT
                );
                CREATE TABLE IF NOT EXISTS incidents (
                    id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    title TEXT NOT NULL,
                    body TEXT NOT NULL,
                    operator_note TEXT,
                    dedup_key TEXT NOT NULL,
                    collapse_key TEXT,
                    state TEXT NOT NULL,
                    occurrences INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    acknowledged_at REAL,
                    resolved_at REAL,
                    snoozed_until REAL,
                    event_type TEXT,
                    producer TEXT,
                    plugin TEXT,
                    correlation_id TEXT,
                    parent_event_id TEXT,
                    parent_incident_id TEXT,
                    peer_ip TEXT,
                    source_ip TEXT,
                    proxy_ip TEXT,
                    forwarded_for TEXT,
                    consumer_policy_revision INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS consumers (
                    id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    name TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    token_fingerprint TEXT NOT NULL,
                    max_severity TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    quiet_hours_json TEXT,
                    profile_type TEXT,
                    profile_key TEXT,
                    operator_note TEXT,
                    policy_revision INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS consumer_token_replacements (
                    consumer_id TEXT PRIMARY KEY REFERENCES consumers(id),
                    base_fingerprint TEXT NOT NULL,
                    token_hash TEXT NOT NULL UNIQUE,
                    fingerprint TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS consumer_policy_stages (
                    consumer_id TEXT NOT NULL REFERENCES consumers(id),
                    stage INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    target_json TEXT NOT NULL,
                    step_id TEXT,
                    platform TEXT,
                    action TEXT,
                    previous_step_id TEXT,
                    retry_interval_seconds REAL,
                    max_repeats INTEGER,
                    PRIMARY KEY (consumer_id, stage)
                );
                CREATE TABLE IF NOT EXISTS consumer_policy_history (
                    consumer_id TEXT NOT NULL REFERENCES consumers(id),
                    revision INTEGER NOT NULL,
                    stage INTEGER NOT NULL,
                    kind TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    target_json TEXT NOT NULL,
                    step_id TEXT,
                    platform TEXT,
                    action TEXT,
                    previous_step_id TEXT,
                    retry_interval_seconds REAL,
                    max_repeats INTEGER,
                    PRIMARY KEY (consumer_id, revision, stage)
                );
                CREATE TABLE IF NOT EXISTS deliveries (
                    id TEXT PRIMARY KEY,
                    incident_id TEXT NOT NULL REFERENCES incidents(id),
                    channel TEXT NOT NULL,
                    delivery_key TEXT NOT NULL UNIQUE,
                    due_at REAL NOT NULL,
                    status TEXT NOT NULL,
                    attempt INTEGER NOT NULL,
                    claimed_at REAL,
                    last_error TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    result_json TEXT
                );
                CREATE TABLE IF NOT EXISTS audit_events (
                    id TEXT PRIMARY KEY,
                    incident_id TEXT,
                    type TEXT NOT NULL,
                    actor TEXT,
                    payload_json TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS resolution_events (
                    idempotency_key TEXT PRIMARY KEY,
                    event_id TEXT NOT NULL,
                    project TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    dedup_key TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    incident_id TEXT,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS health_plan_selections (
                    incident_id TEXT PRIMARY KEY REFERENCES incidents(id),
                    plan_id TEXT NOT NULL,
                    event_id TEXT,
                    idempotency_key TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS telegram_updates (
                    update_id INTEGER PRIMARY KEY,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS notification_mutes (
                    project TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    dedup_key TEXT NOT NULL,
                    muted_at REAL NOT NULL,
                    muted_by TEXT NOT NULL,
                    unmuted_at REAL,
                    unmuted_by TEXT,
                    match_mode TEXT NOT NULL DEFAULT 'exact',
                    PRIMARY KEY (project, recipient, dedup_key)
                );
                CREATE TABLE IF NOT EXISTS source_severity_overrides (
                    project TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    severity TEXT NOT NULL,
                    updated_at REAL NOT NULL,
                    updated_by TEXT NOT NULL,
                    PRIMARY KEY (project, recipient)
                );
                CREATE TABLE IF NOT EXISTS runtime_settings (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS health_diagnosis_policy (
                    project TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL,
                    generation INTEGER NOT NULL,
                    updated_by TEXT NOT NULL,
                    updated_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS question_phone_calls (
                    request_id TEXT PRIMARY KEY,
                    attempt_id TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL DEFAULT 'queued',
                    created_at REAL NOT NULL,
                    next_attempt_at REAL NOT NULL,
                    call_id TEXT UNIQUE,
                    deadline REAL,
                    actor TEXT,
                    reason TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS question_phone_due ON question_phone_calls(state,next_attempt_at);
                CREATE TABLE IF NOT EXISTS call_problem_budgets (
                    scope_key TEXT PRIMARY KEY,
                    last_attempt_at REAL NOT NULL,
                    last_delivery_id TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS selection_receipts (
                    request_id TEXT PRIMARY KEY,
                    incident_id TEXT NOT NULL,
                    choice_id TEXT NOT NULL,
                    label TEXT NOT NULL,
                    source TEXT NOT NULL,
                    actor TEXT,
                    chat_id TEXT,
                    message_id INTEGER,
                    created_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS human_requests (
                    request_id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    recipient TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    message TEXT NOT NULL,
                    original_text TEXT,
                    choices_json TEXT NOT NULL,
                    allowed_actors_json TEXT NOT NULL,
                    state TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL,
                    response_value TEXT,
                    response_actor TEXT,
                    resolved_at REAL,
                    cancelled_at REAL,
                    cancelled_by TEXT,
                    telegram_chat_id TEXT,
                    telegram_message_id INTEGER,
                    telegram_document_message_id INTEGER,
                    telegram_document_file_id TEXT,
                    telegram_document_state TEXT,
                    incident_id TEXT,
                    native_harness TEXT,
                    native_session_id TEXT,
                    native_cwd TEXT,
                    kind TEXT NOT NULL DEFAULT 'user',
                    task_decision_ref TEXT
                );
                CREATE TABLE IF NOT EXISTS matrix_reply_receipts (
                    reply_event_id TEXT PRIMARY KEY,
                    delivery_id TEXT NOT NULL,
                    incident_id TEXT NOT NULL,
                    consumer_id TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    room_id TEXT NOT NULL,
                    bound_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS human_request_completions (
                    request_id TEXT PRIMARY KEY,
                    result_ref TEXT NOT NULL,
                    harness TEXT NOT NULL,
                    session_id TEXT NOT NULL,
                    cwd TEXT NOT NULL,
                    actor TEXT,
                    state TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    reason TEXT,
                    next_attempt_at REAL NOT NULL,
                    card_state TEXT NOT NULL DEFAULT 'pending',
                    card_next_attempt_at REAL NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                """
            )
            # Extend the existing project/recipient/dedup rule, preserving every mute.
            mute_columns = {str(row["name"]) for row in self._connection.execute("PRAGMA table_info(notification_mutes)")}
            if "auto_ai_by_source" not in mute_columns:
                self._connection.execute("ALTER TABLE notification_mutes ADD COLUMN auto_ai_by_source TEXT NOT NULL DEFAULT '{}'")
            if "revision" not in mute_columns:
                self._connection.execute("ALTER TABLE notification_mutes ADD COLUMN revision INTEGER NOT NULL DEFAULT 0")
            # 'project' rows silence every dedup key of one source at once: keys
            # that embed a varying detail (fail2ban embeds the banned IP) never
            # match an exact mute again.
            if "match_mode" not in mute_columns:
                self._connection.execute("ALTER TABLE notification_mutes ADD COLUMN match_mode TEXT NOT NULL DEFAULT 'exact'")
            incident_columns = {str(row["name"]) for row in self._connection.execute("PRAGMA table_info(incidents)")}
            event_columns = {str(row["name"]) for row in self._connection.execute("PRAGMA table_info(events)")}
            if 'payload_sha256' not in event_columns:
                self._connection.execute('ALTER TABLE events ADD COLUMN payload_sha256 TEXT')
            for column in ("event_type", "producer", "plugin", "correlation_id", "parent_event_id", "parent_incident_id", "peer_ip", "source_ip", "proxy_ip", "forwarded_for"):
                if column not in event_columns:
                    self._connection.execute(f"ALTER TABLE events ADD COLUMN {column} TEXT")
            if "consumer_id" not in incident_columns:
                self._connection.execute("ALTER TABLE incidents ADD COLUMN consumer_id TEXT REFERENCES consumers(id)")
            if "operator_note" not in incident_columns:
                self._connection.execute("ALTER TABLE incidents ADD COLUMN operator_note TEXT")
            for column in ("event_type", "producer", "plugin", "correlation_id", "parent_event_id", "parent_incident_id", "peer_ip", "source_ip", "proxy_ip", "forwarded_for"):
                if column not in incident_columns:
                    self._connection.execute(f"ALTER TABLE incidents ADD COLUMN {column} TEXT")
            for column, definition in (("telegram_card_owner_id", "TEXT"), ("telegram_card_updated_at", "REAL"),
                                       ("telegram_card_projection", "TEXT"), ("native_projection_json", "TEXT"),
                                       ("native_polled_at", "REAL"), ("last_signal_at", "REAL")):
                if column not in incident_columns:
                    self._connection.execute(f"ALTER TABLE incidents ADD COLUMN {column} {definition}")
            if not any(row['name'] == 'readback_started_at' for row in self._connection.execute('PRAGMA table_info(question_phone_calls)')):
                self._connection.execute('ALTER TABLE question_phone_calls ADD COLUMN readback_started_at REAL')
            delivery_columns = {str(row["name"]) for row in self._connection.execute("PRAGMA table_info(deliveries)")}
            if "target_json" not in delivery_columns:
                self._connection.execute("ALTER TABLE deliveries ADD COLUMN target_json TEXT NOT NULL DEFAULT '{}'")
            human_request_columns = {str(row["name"]) for row in self._connection.execute("PRAGMA table_info(human_requests)")}
            completion_columns = {str(row["name"]) for row in self._connection.execute("PRAGMA table_info(human_request_completions)")}
            for column, definition in (
                ("task_context_json", "TEXT"),
                ("task_decision_ref", "TEXT"),
                ("task_input_sha256", "TEXT"),
                ("task_notification_state", "TEXT NOT NULL DEFAULT 'not_applicable'"),
                ("task_notified_at", "REAL"),
                ("task_deadline_at", "REAL"),
                ("task_decision_source", "TEXT"),
                ("task_decision_value", "TEXT"),
                ("task_decision_actor", "TEXT"),
                ("task_decided_at", "REAL"),
                ("task_decision_evidence_json", "TEXT"),
                ("task_control_state", "TEXT NOT NULL DEFAULT 'clear'"),
                ("task_control_kind", "TEXT"),
                ("task_control_id", "TEXT"),
                ("task_control_epoch", "INTEGER NOT NULL DEFAULT 0"),
                ("task_control_requested_at", "REAL"),
                ("task_control_lease_until", "REAL"),
                ("task_control_ack_ref", "TEXT"),
                ("task_control_ack_epoch", "INTEGER"),
                ("task_control_ack_at", "REAL"),
                ("task_control_effects_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("task_resume_ref", "TEXT"),
                ("task_resumed_at", "REAL"),
                ("task_late_instructions_json", "TEXT NOT NULL DEFAULT '[]'"),
            ):
                if column not in human_request_columns:
                    self._connection.execute(f"ALTER TABLE human_requests ADD COLUMN {column} {definition}")
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS human_requests_task_due ON human_requests(task_deadline_at) "
                "WHERE task_context_json IS NOT NULL AND state='pending'"
            )
            self._connection.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS human_requests_task_decision_ref "
                "ON human_requests(task_decision_ref) WHERE task_decision_ref IS NOT NULL"
            )
            for column, definition in (("card_state", "TEXT NOT NULL DEFAULT 'pending'"),
                                       ("card_next_attempt_at", "REAL NOT NULL DEFAULT 0"),
                                       ("registry_request_id", "TEXT"),
                                       ("herder_idempotency_key", "TEXT"),
                                       ("herder_receipt", "TEXT"),
                                       ("herder_input_id", "TEXT")):
                if column not in completion_columns:
                    self._connection.execute(f"ALTER TABLE human_request_completions ADD COLUMN {column} {definition}")
            if "telegram_chat_id" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN telegram_chat_id TEXT")
            if "telegram_message_id" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN telegram_message_id INTEGER")
            if "original_text" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN original_text TEXT")
            if "telegram_document_message_id" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN telegram_document_message_id INTEGER")
            if "telegram_document_state" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN telegram_document_state TEXT")
            if "telegram_document_file_id" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN telegram_document_file_id TEXT")
            if "progress_json" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN progress_json TEXT")
            if "telegram_progress_confirmed_at" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN telegram_progress_confirmed_at REAL")
            if "incident_id" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN incident_id TEXT")
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS human_requests_incident ON human_requests(incident_id)")
            if "kind" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN kind TEXT NOT NULL DEFAULT 'user'")
            for column in ("native_harness", "native_session_id", "native_cwd"):
                if column not in human_request_columns:
                    self._connection.execute(f"ALTER TABLE human_requests ADD COLUMN {column} TEXT")
            if "response_result_ref" not in human_request_columns:
                self._connection.execute("ALTER TABLE human_requests ADD COLUMN response_result_ref TEXT")
            # Freeze historical references before changing the future UUID
            # generator. An existing completion outbox is authoritative.
            historical_answers = self._connection.execute(
                "SELECT h.request_id, h.response_value, h.response_actor, c.result_ref"
                " FROM human_requests h LEFT JOIN human_request_completions c ON c.request_id=h.request_id"
                " WHERE h.state='resolved' AND h.response_result_ref IS NULL AND h.response_value IS NOT NULL",
            ).fetchall()
            for answer in historical_answers:
                result_ref = answer["result_ref"] or self._legacy_selection_result_ref(
                    str(answer["request_id"]), answer["response_value"], str(answer["response_actor"] or ""))
                self._connection.execute("UPDATE human_requests SET response_result_ref=? WHERE request_id=?",
                                         (result_ref, answer["request_id"]))
            for column, definition in (
                ("policy_step_id", "TEXT"),
                ("repeat_number", "INTEGER"),
                ("result_json", "TEXT"),
            ):
                if column not in delivery_columns:
                    self._connection.execute(f"ALTER TABLE deliveries ADD COLUMN {column} {definition}")
            # An old uncertain row is an unfinished observation, never a
            # terminal delivery outcome. Move it into the explicit readback
            # queue before any worker can treat it as history.
            self._connection.execute(
                "UPDATE deliveries SET status = ? WHERE status = 'uncertain'",
                (RECONCILIATION_PENDING,),
            )
            # Older databases stored health selections only as events. Seed the
            # durable single-winner guard without rewriting or deleting history.
            # Only events since the previous start are read, not the history.
            from . import startup_watermark
            selections_after, selections_through = startup_watermark.window(self._connection, "health_plan_selections")
            existing_health_selections = self._connection.execute(
                "SELECT incident_id, event_id, idempotency_key, payload_json, created_at FROM events "
                "WHERE rowid > ? AND rowid <= ? AND event_type = 'health.plan_selected' ORDER BY created_at",
                (selections_after, selections_through),
            ).fetchall()
            for row in existing_health_selections:
                try:
                    payload = json.loads(str(row["payload_json"]) or "{}")
                except (TypeError, ValueError):
                    payload = {}
                plan_id = str(payload.get("plan_id") or "")[:64]
                if plan_id:
                    self._connection.execute(
                        "INSERT OR IGNORE INTO health_plan_selections(incident_id, plan_id, event_id, idempotency_key, created_at) VALUES (?, ?, ?, ?, ?)",
                        (row["incident_id"], plan_id, row["event_id"], row["idempotency_key"], row["created_at"]),
                    )
            startup_watermark.advance(self._connection, "health_plan_selections", selections_through)
            policy_columns = {str(row["name"]) for row in self._connection.execute("PRAGMA table_info(consumer_policy_stages)")}
            consumer_columns = {str(row["name"]) for row in self._connection.execute("PRAGMA table_info(consumers)")}
            if "quiet_hours_json" not in consumer_columns:
                self._connection.execute("ALTER TABLE consumers ADD COLUMN quiet_hours_json TEXT")
            for column in ("profile_type", "profile_key", "operator_note"):
                if column not in consumer_columns:
                    self._connection.execute(f"ALTER TABLE consumers ADD COLUMN {column} TEXT")
            self._connection.execute(
                "UPDATE consumers SET quiet_hours_json = ? WHERE quiet_hours_json IS NULL",
                (json.dumps(self._normalize_quiet_hours(self._default_quiet_hours), sort_keys=True),),
            )
            self._connection.execute("UPDATE consumers SET profile_type = 'custom' WHERE profile_type IS NULL")
            for column, definition in (
                ("step_id", "TEXT"),
                ("platform", "TEXT"),
                ("action", "TEXT"),
                ("previous_step_id", "TEXT"),
                ("retry_interval_seconds", "REAL"),
                ("max_repeats", "INTEGER"),
            ):
                if column not in policy_columns:
                    self._connection.execute(f"ALTER TABLE consumer_policy_stages ADD COLUMN {column} {definition}")
            # The consumer backfill above has acquired the writer lock. Older
            # incidents already refer to revision zero via the column default.
            for table, column in (("incidents", "consumer_policy_revision"), ("consumers", "policy_revision")):
                columns = {row["name"] for row in self._connection.execute(f"PRAGMA table_info({table})")}
                if column not in columns:
                    self._connection.execute(f"ALTER TABLE {table} ADD COLUMN {column} INTEGER NOT NULL DEFAULT 0")
            current_columns = ", ".join(f"s.{column}" for column in _POLICY_STAGE_COLUMNS)
            archived_columns = ", ".join(_POLICY_STAGE_COLUMNS)
            self._connection.execute(
                "CREATE VIEW IF NOT EXISTS versioned_consumer_policy_stages AS "
                f"SELECT c.policy_revision AS revision, {current_columns} "
                "FROM consumer_policy_stages s JOIN consumers c ON c.id = s.consumer_id "
                f"UNION ALL SELECT revision, {archived_columns} FROM consumer_policy_history"
            )
            self._connection.execute("DROP INDEX IF EXISTS incidents_open_dedup")
            self._connection.execute("CREATE TABLE IF NOT EXISTS incident_discard_tombstones (incident_id TEXT PRIMARY KEY, project TEXT NOT NULL, recipient TEXT NOT NULL, consumer_id TEXT, dedup_key TEXT NOT NULL, correlation_id TEXT NOT NULL, revision TEXT NOT NULL, actor TEXT NOT NULL, created_at REAL NOT NULL)")
            discard_columns = {str(row['name']) for row in self._connection.execute('PRAGMA table_info(incident_discard_tombstones)')}
            if 'consumer_id' not in discard_columns:
                if self._connection.execute('SELECT 1 FROM incident_discard_tombstones t LEFT JOIN incidents i ON i.id=t.incident_id WHERE i.id IS NULL LIMIT 1').fetchone():
                    raise RuntimeError('orphan discard tombstone cannot be migrated safely')
                self._connection.execute('ALTER TABLE incident_discard_tombstones ADD COLUMN consumer_id TEXT')
                self._connection.execute('UPDATE incident_discard_tombstones SET consumer_id=(SELECT consumer_id FROM incidents WHERE id=incident_discard_tombstones.incident_id)')
            _ensure_migration_index(
                self._connection, "incident_discard_episode", "incident_discard_tombstones",
                "CREATE INDEX incident_discard_episode ON incident_discard_tombstones(project,recipient,consumer_id,dedup_key,correlation_id)",
            )
            _ensure_migration_index(
                self._connection, "incidents_open_dedup_scope", "incidents",
                "CREATE UNIQUE INDEX incidents_open_dedup_scope "
                "ON incidents(project, recipient, IFNULL(consumer_id, ''), dedup_key, IFNULL(correlation_id, '')) "
                "WHERE state NOT IN ('resolved','discarded','closed_silent')",
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS incidents_health_episode "
                "ON incidents(project, recipient, IFNULL(consumer_id, ''), dedup_key, correlation_id, state, resolved_at DESC)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS events_incident_type_created "
                "ON events(incident_id, event_type, created_at DESC)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS deliveries_status ON deliveries(status)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS deliveries_incident_channel_status "
                "ON deliveries(incident_id, channel, status)"
            )
            # Call health and the repair loop ask for one channel; without it
            # every /health walks all sent deliveries.
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS deliveries_channel_status_updated "
                "ON deliveries(channel, status, updated_at)"
            )
            self._connection.execute('CREATE INDEX IF NOT EXISTS incidents_telegram_owner ON incidents(telegram_card_owner_id)')
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS incidents_connection_tests ON incidents(consumer_id, created_at DESC, id DESC) "
                f"WHERE event_type='{CONNECTION_TEST_EVENT}'"
            )
            self._connection.execute('CREATE INDEX IF NOT EXISTS incidents_telegram_family ON incidents(project,recipient,collapse_key,created_at)')
            self._connection.execute('CREATE INDEX IF NOT EXISTS incidents_native_poll ON incidents(state,native_polled_at)')
            # Archive candidate selection correlates each session with its
            # audit history while holding the shared center lock. Without
            # this index accumulated audit rows stall cards and dispatch.
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS audit_events_incident_type_created "
                "ON audit_events(incident_id, type, created_at)"
            )
            self._connection.execute(
                "CREATE INDEX IF NOT EXISTS audit_events_type_created "
                "ON audit_events(type, created_at)"
            )
            self._ensure_builtin_profiles()

    def _ensure_builtin_profiles(self) -> None:
        """Materialize the three built-in routes as ordinary delivery profiles."""
        now = time.time()
        quiet_hours = json.dumps(self._normalize_quiet_hours(self._default_quiet_hours), sort_keys=True)
        for profile_key, max_severity in (("emergency", "emergency"), ("important", "important"), ("log", "critical")):
            self._connection.execute(
                "INSERT OR IGNORE INTO consumers(id, project, name, token_hash, token_fingerprint, max_severity, created_at, updated_at, quiet_hours_json, profile_type, profile_key, operator_note) VALUES (?, '*', ?, ?, ?, ?, ?, ?, ?, 'builtin', ?, NULL)",
                (f"profile_{profile_key}", profile_key.title(), f"builtin:{profile_key}", f"builtin-{profile_key}", max_severity, now, now, quiet_hours, profile_key),
            )

    def _health_diagnosis_env_candidates(self) -> dict[str, list[bool]]:
        """Collect explicit legacy policy values without exposing credentials."""
        candidates: dict[str, list[bool]] = {}
        for scope in self._tokens.values():
            if not isinstance(scope, Mapping):
                continue
            project = str(scope.get("project") or "").strip()
            jobs = scope.get("agent_jobs")
            if (not project or project == "*" or not isinstance(jobs, (list, tuple))
                    or HEALTH_DIAGNOSIS_AGENT_JOB not in {str(value) for value in jobs}
                    or "automatic_health_diagnosis" not in scope):
                continue
            candidates.setdefault(project, []).append(bool(scope["automatic_health_diagnosis"]))
        for grant in self._consumer_verifier_grants:
            project = str(grant.get("project") or "").strip()
            jobs = grant.get("agent_jobs")
            if (not project or project == "*" or not isinstance(jobs, (list, tuple))
                    or HEALTH_DIAGNOSIS_AGENT_JOB not in {str(value) for value in jobs}
                    or "automatic_health_diagnosis" not in grant):
                continue
            candidates.setdefault(project, []).append(bool(grant["automatic_health_diagnosis"]))
        return candidates

    def _health_diagnosis_env_default(self, project: str, fallback: bool = True) -> bool:
        """Resolve the old local policy conservatively during migration."""
        values = self._health_diagnosis_env_candidates().get(str(project), [])
        return all(values) if values else bool(fallback)

    def _seed_health_diagnosis_policies(self) -> None:
        """Seed explicit env policy once; never overwrite replicated state."""
        candidates = self._health_diagnosis_env_candidates()
        if not candidates:
            return
        now = time.time()
        with self._lock, self._connection:
            for project, values in candidates.items():
                enabled = all(values)
                self._connection.execute(
                    "INSERT OR IGNORE INTO health_diagnosis_policy(project, enabled, generation, updated_by, updated_at) VALUES (?, ?, 0, ?, ?)",
                    (project, int(enabled), "bootstrap:environment", now),
                )

    def get_health_diagnosis_policy(self, project: str, default_enabled: bool = True) -> dict[str, Any]:
        """Read the replicated project pause policy with a legacy fallback."""
        project = str(project or "").strip()
        if not project:
            raise ValidationError("health diagnosis policy project is required")
        with self._lock:
            row = self._connection.execute(
                "SELECT project, enabled, generation, updated_by, updated_at FROM health_diagnosis_policy WHERE project=?",
                (project,),
            ).fetchone()
        if row is None:
            return {
                "project": project,
                "enabled": bool(default_enabled),
                "generation": 0,
                "updated_by": "environment:legacy",
                "updated_at": None,
                "source": "environment",
            }
        return {
            "project": str(row["project"]),
            "enabled": bool(row["enabled"]),
            "generation": int(row["generation"]),
            "updated_by": str(row["updated_by"]),
            "updated_at": float(row["updated_at"]),
            "source": "mesh-store",
        }

    def set_health_diagnosis_policy(
        self,
        project: str,
        enabled: bool,
        actor: str,
        *,
        expected_generation: int | None = None,
    ) -> dict[str, Any]:
        """CAS-update one project's replicated automatic diagnosis policy."""
        project = str(project or "").strip()
        actor = str(actor or "").strip()
        if not project or project == "*" or len(project) > 128:
            raise ValidationError("health diagnosis policy project is invalid")
        if type(enabled) is not bool:
            raise ValidationError("health diagnosis policy enabled must be boolean")
        if not actor or len(actor) > 128 or any(ord(char) < 32 or ord(char) == 127 for char in actor):
            raise ValidationError("health diagnosis policy actor is invalid")
        if expected_generation is not None and (type(expected_generation) is not int or expected_generation < 0):
            raise ValidationError("health diagnosis policy generation is invalid")
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT enabled, generation FROM health_diagnosis_policy WHERE project=?",
                (project,),
            ).fetchone()
            current_generation = int(row["generation"]) if row is not None else 0
            if expected_generation is not None and current_generation != expected_generation:
                raise ValidationError("health diagnosis policy changed; reload before saving")
            next_generation = current_generation + 1
            if row is None:
                self._connection.execute(
                    "INSERT INTO health_diagnosis_policy(project, enabled, generation, updated_by, updated_at) VALUES (?, ?, ?, ?, ?)",
                    (project, int(enabled), next_generation, actor, now),
                )
            else:
                self._connection.execute(
                    "UPDATE health_diagnosis_policy SET enabled=?, generation=?, updated_by=?, updated_at=? WHERE project=? AND generation=?",
                    (int(enabled), next_generation, actor, now, project, current_generation),
                )
            self._audit(None, "health_diagnosis_policy_changed", actor, {
                "project": project,
                "enabled": enabled,
                "generation": next_generation,
            })
        return self.get_health_diagnosis_policy(project, enabled)

    @staticmethod
    def _load_consumer_verifier_grants(value: list[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
        """Load bounded, non-secret server policy; never accept event claims."""
        if value is None:
            raw = os.environ.get('NOTICEPLACE_CONSUMER_VERIFIER_GRANTS_JSON', '[]')
            if len(raw.encode('utf-8')) > 1048576:
                raise ValidationError('consumer verifier grants exceed policy size limit')
            try:
                value = json.loads(raw)
            except (ValueError, TypeError):
                raise ValidationError('consumer verifier grants must be a JSON list') from None
        if not isinstance(value, list) or len(value) > 1024:
            raise ValidationError('consumer verifier grants must be a bounded list')
        policy_fields = {'agent_jobs', 'automatic_health_diagnosis', 'suppress_owner_delivery'}
        allowed = {'consumer_id', 'project', 'incident_role', 'verification_owned_sources', 'verification_sources'} | policy_fields
        result = []
        def bounded(item):
            return isinstance(item, str) and bool(item.strip()) and len(item) <= 128 and not any(ord(c) < 32 or ord(c) == 127 for c in item)
        for grant in value:
            if (not isinstance(grant, Mapping) or set(grant) - allowed
                    or not bounded(grant.get('consumer_id')) or not bounded(grant.get('project'))
                    or grant.get('incident_role') not in ('verifier', 'executor')):
                raise ValidationError('invalid consumer verifier grant identity or role')
            for field in ('verification_owned_sources', 'automatic_health_diagnosis', 'suppress_owner_delivery'):
                if field in grant and not isinstance(grant[field], bool):
                    raise ValidationError('consumer policy flags must be boolean')
            sources = grant.get('verification_sources', [])
            if not isinstance(sources, list) or len(sources) > 1024 or not all(bounded(item) for item in sources):
                raise ValidationError('consumer verification sources must be a bounded string list')
            if 'agent_jobs' in grant and (not isinstance(grant['agent_jobs'], list)
                    or grant['agent_jobs'] not in ([], [HEALTH_DIAGNOSIS_AGENT_JOB])):
                raise ValidationError('consumer policy permits only health-diagnosis')
            if policy_fields.intersection(grant) and (grant['incident_role'] != 'verifier'
                    or not sources or len(sources) != len(set(sources))
                    or any('*' in item for item in [grant['consumer_id'], grant['project'], *sources])):
                raise ValidationError('consumer diagnosis policy requires an exact independent verifier grant')
            result.append({**grant, 'verification_sources': list(sources)})
        return result

    def _token_scope(self, token: str, *, readonly: bool = False) -> Mapping[str, Any]:
        """Resolve one token's stored scope without a project comparison."""
        scope = self._tokens.get(token)
        if scope is None:
            token_hash = hashlib.sha256(token.encode("utf-8")).hexdigest()
            connection = self._read_connection if readonly else self._connection
            # Two threads on one connection spoil each other's cached statement:
            # a valid event was refused with a false "invalid bearer token".
            with self._lock if connection is self._connection else nullcontext():
                row = connection.execute(
                    "SELECT id, project, max_severity FROM consumers WHERE token_hash=? "
                    "UNION ALL SELECT c.id, c.project, c.max_severity FROM consumer_token_replacements r "
                    "JOIN consumers c ON c.id=r.consumer_id AND c.token_fingerprint=r.base_fingerprint "
                    "WHERE r.token_hash=? LIMIT 1",
                    (token_hash, token_hash),
                ).fetchone()
            if row is None:
                raise AuthorizationError("invalid bearer token")
            scope = {"project": row["project"], "max_severity": row["max_severity"], "consumer_id": row["id"]}
            # Consumer intake tokens remain DB-authenticated on every call.
            # A server-owned exact-ID grant adds bounded verification/AI policy;
            # it never copies a bearer or overrides the stored project/ceiling.
            grants = [grant for grant in self._tokens.values()
                      if grant.get('incident_role') == 'verifier'
                      and grant.get('project') == row['project']
                      and isinstance(grant.get('verification_consumer_ids'), (list, tuple))
                      and row['id'] in grant['verification_consumer_ids']]
            grants.extend(grant for grant in self._consumer_verifier_grants
                          if grant['incident_role'] == 'verifier'
                          and grant['project'] == row['project'] and grant['consumer_id'] == row['id'])
            if len(grants) == 1:
                grant = grants[0]
                scope.update(incident_role='verifier', principal_id='consumer:' + str(row['id']))
                for field in ('verification_owned_sources', 'verification_sources'):
                    if field in grant:
                        scope[field] = grant[field]
                # Policy is authoritative only for the same unique grant as
                # verification. Ambiguous grants must not retain launch rights.
                if grant.get('consumer_id') and any(field in grant for field in
                        ('agent_jobs', 'automatic_health_diagnosis', 'suppress_owner_delivery')):
                    scope['_consumer_agent_sources'] = list(grant['verification_sources'])
                if isinstance(grant.get('agent_jobs'), (list, tuple)) and grant.get('agent_jobs'):
                    scope['agent_jobs'] = [str(value) for value in grant['agent_jobs']]
                if 'automatic_health_diagnosis' in grant:
                    scope['automatic_health_diagnosis'] = grant['automatic_health_diagnosis']
                # Owner policy 23:55: detections stay internal; the grant also
                # carries the owner-facing delivery suppression.
                if grant.get('suppress_owner_delivery'):
                    scope['suppress_owner_delivery'] = True
        return scope

    def _scope(self, token: str, project: str, *, readonly: bool = False) -> Mapping[str, Any]:
        """Validate a token's project boundary without requiring an event severity."""
        scope = self._token_scope(token, readonly=readonly)
        if scope.get("project") not in ("*", project):
            raise AuthorizationError("token is not allowed for this project")
        return scope

    def _token(self, token: str, event: Mapping[str, Any]) -> Mapping[str, Any]:
        """Validate token project and severity boundaries; raises AuthorizationError."""
        scope = self._scope(token, str(event.get("project") or ""))
        self._require_severity(scope, str(event.get("severity") or ""))
        return scope

    @staticmethod
    def _require_severity(scope: Mapping[str, Any], severity: str) -> None:
        """Reject a scope that is not allowed to create or resolve this severity."""
        maximum = scope.get("max_severity", "notice")
        if severity not in SEVERITIES or maximum not in SEVERITIES or SEVERITIES.index(severity) > SEVERITIES.index(maximum):
            raise AuthorizationError("token is not allowed for this severity")

    def authorize_incident(self, token: str, incident_id: str) -> None:
        """Authorize a token to read or mutate one incident; raises AuthorizationError."""
        incident = self.get_incident(incident_id)
        if incident is None:
            if token not in self._tokens:
                raise AuthorizationError("invalid bearer token")
            return
        scope = self._scope(token, str(incident["project"]))
        self._require_severity(scope, str(incident["severity"]))

    def authorize_project(self, token: str, project: str) -> None:
        """Authorize a project-scoped operator read without exposing token data."""
        # Every caller of this method reads before opening a transaction, so the
        # authorization read never has to observe uncommitted rows.
        self._scope(token, project, readonly=True)

    @staticmethod
    def _validate_execution_identity(value: Any) -> None:
        """Optional producer display metadata, never delivery/execution authority."""
        fields = {"harness", "session_id", "model", "cwd", "session_url"}
        if not isinstance(value, Mapping) or set(value) - fields or not {"harness", "session_id"} <= set(value):
            raise ValidationError("execution_identity must contain only bounded native display fields")
        for key, limit in (("harness", 32), ("session_id", 512), ("model", 256), ("cwd", 2048), ("session_url", 2048)):
            if key in value and (not isinstance(value[key], str) or len(value[key]) > limit
                                 or any(ord(char) < 32 or ord(char) == 127 for char in value[key])):
                raise ValidationError(f"execution_identity.{key} must be a bounded string without control characters")
        if value["harness"] not in {"opencode", "codex", "hermes", "zcode", "claude", "qoder", "fast-agent", "chatgpt"}:
            raise ValidationError("execution_identity harness is unsupported")
        if not value["session_id"].strip() or value["session_id"] != value["session_id"].strip():
            raise ValidationError("execution_identity requires the actual native session id")
        if "cwd" in value and not os.path.isabs(value["cwd"]):
            raise ValidationError("execution_identity cwd must be absolute")
        if "session_url" in value:
            expected = "https://agent.bezrabotnyi.com/#/session/" + urllib.parse.quote(
                f"{value['harness']}:{value['session_id']}", safe="!'()*")  # Producer encodeURIComponent.
            if value["session_url"] != expected:
                raise ValidationError("execution_identity URL must match the exact native identity")

    @staticmethod
    def _validate_event(event: Mapping[str, Any]) -> None:
        """Validate the intentionally small v1 event contract; raises ValidationError."""
        required = ("project", "recipient", "kind", "severity", "title", "dedup_key")
        missing = [key for key in required if not str(event.get(key) or "").strip()]
        if missing:
            raise ValidationError(f"missing required event fields: {', '.join(missing)}")
        if event.get("schema", "notify.event.v1") != "notify.event.v1":
            raise ValidationError("unsupported event schema")
        if 'source_context' in event:
            from .source_context import normalize_source_context
            try:
                normalize_source_context(event['source_context'])
            except ValueError as error:
                raise ValidationError(str(error)) from error
        if "execution_identity" in event:
            NotificationCenter._validate_execution_identity(event["execution_identity"])
        if str(event["severity"]) not in SEVERITIES:
            raise ValidationError("unsupported severity")
        if str(event["kind"]) not in ("incident", "notification", "audit", "log"):
            raise ValidationError("unsupported kind")
        operator_note = event.get("operator_note")
        if operator_note is not None and (not isinstance(operator_note, str) or len(operator_note.strip()) > 500):
            raise ValidationError("operator_note must be a string of at most 500 characters")
        choice_request_id = event.get("choice_request_id")
        choices = event.get("choices")
        if choice_request_id is not None or choices is not None:
            if not isinstance(choice_request_id, str) or not _CHOICE_REQUEST_ID_RE.fullmatch(choice_request_id.strip()):
                raise ValidationError("choice_request_id must be a bounded safe identifier")
            if not isinstance(choices, list) or not 2 <= len(choices) <= 4:
                raise ValidationError("choices must contain between two and four entries")
            seen_choice_ids: set[str] = set()
            for choice in choices:
                if not isinstance(choice, Mapping) or set(choice) != {"choice_id", "label"}:
                    raise ValidationError("choices may contain only choice_id and label")
                choice_id = str(choice.get("choice_id") or "").strip()
                label = choice.get("label")
                if not _CHOICE_ID_RE.fullmatch(choice_id):
                    raise ValidationError("choice_id must be a bounded safe identifier")
                if not isinstance(label, str) or not 1 <= len(label.strip()) <= 128:
                    raise ValidationError("choice label must be between 1 and 128 characters")
                if choice_id in seen_choice_ids:
                    raise ValidationError("choice_id values must be unique")
                seen_choice_ids.add(choice_id)
        for field, limit in (("event_type", 128), ("producer", 128), ("plugin", 128), ("correlation_id", 256), ("parent_event_id", 128), ("parent_incident_id", 128)):
            value = event.get(field)
            if value is not None and (not isinstance(value, str) or len(value.strip()) > limit):
                raise ValidationError(f"{field} must be a string of at most {limit} characters")
        forbidden = sorted(
            set(event).intersection(
                {"target", "platform", "phone_number", "command", "delay_seconds", "retry", "stage", "url", "harness", "cwd", "prompt", "tool", "mcp", "credential", "credentials", "token", "secret", "callback_url"}
            )
        )
        if forbidden:
            raise ValidationError(f"event contains forbidden authority fields (forbidden delivery authority fields): {', '.join(forbidden)}")
        agent_job = event.get("agent_job")
        if agent_job is not None:
            if not isinstance(agent_job, str) or not agent_job or len(agent_job) > 128 or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for character in agent_job):
                raise ValidationError("agent_job must be a safe allowlisted identifier")

    @staticmethod
    def _validate_resolution(event: Mapping[str, Any]) -> None:
        """Validate a minimal source-driven resolution event."""
        required = ("project", "recipient", "dedup_key")
        missing = [key for key in required if not str(event.get(key) or "").strip()]
        if missing:
            raise ValidationError(f"missing required resolution fields: {', '.join(missing)}")
        if event.get("schema", "notify.event.v1") != "notify.event.v1" or event.get("action") != "resolve":
            raise ValidationError("unsupported resolution event")

    def _effective_agent_job(self, event: Mapping[str, Any], scope: Mapping[str, Any]) -> str:
        """Resolve producer intent plus the central deterministic diagnosis policy."""
        if ('_consumer_agent_sources' in scope
                and event.get('source_id') not in scope['_consumer_agent_sources']):
            return ''
        project = str(event.get("project") or scope.get("project") or "").strip()
        env_enabled = scope.get("automatic_health_diagnosis", True) is not False
        policy = self.get_health_diagnosis_policy(project, env_enabled)
        diagnosis_enabled = bool(policy["enabled"])
        explicit = str(event.get("agent_job") or "")
        if explicit:
            # A producer cannot bypass the project-level automatic-diagnosis
            # switch by naming the same job explicitly. Trusted operator
            # actions use their separate action handler and remain available.
            if explicit == HEALTH_DIAGNOSIS_AGENT_JOB and not diagnosis_enabled:
                return ""
            return explicit
        if not diagnosis_enabled:
            return ""
        allowed_jobs = {str(value) for value in scope.get("agent_jobs", [])} if isinstance(scope.get("agent_jobs"), (list, tuple)) else set()
        required_health_identity = ("source_id", "host_id", "signal_type", "correlation_id")
        if (
            HEALTH_DIAGNOSIS_AGENT_JOB in allowed_jobs
            and str(event.get("kind") or "") == "incident"
            and str(event.get("event_type") or "").startswith("health.")
            and (str(event.get("severity") or "") in {"critical", "emergency"}
                 or (event.get('event_type') == 'health.degraded' and event.get('severity') in {'notice', 'important'}))
            and all(str(event.get(field) or "").strip() for field in required_health_identity)
        ):
            return HEALTH_DIAGNOSIS_AGENT_JOB
        return ""

    def _source_health_recovery_matches(self, incident_id: str, event: Mapping[str, Any]) -> bool:
        """Accept an unselected health incident's recovery only from the same typed source."""
        if str(event.get("event_type") or "") not in {'health.recovered', 'health.phase_changed'}:
            return False
        if event.get('event_type') == 'health.phase_changed' and event.get('next_severity') not in {'important', 'critical'}:
            return False
        keys = ("source_id", "host_id", "signal_type", "correlation_id")
        recovery_identity = {key: str(event.get(key) or "").strip() for key in keys}
        if not all(recovery_identity.values()):
            return False
        rows = self._connection.execute(
            "SELECT payload_json FROM events WHERE incident_id = ? ORDER BY created_at DESC, rowid DESC",
            (incident_id,),
        ).fetchall()
        for row in rows:
            try:
                source_event = json.loads(str(row["payload_json"]))
            except (TypeError, json.JSONDecodeError):
                continue
            if not isinstance(source_event, dict) or str(source_event.get("event_type") or "") == "health.recovered":
                continue
            if not all(str(source_event.get(key) or "").strip() for key in keys):
                continue
            if not all(str(source_event.get(key) or "").strip() == recovery_identity[key] for key in keys):
                return False
            lifecycle = self.incident_lifecycle(incident_id)
            if lifecycle and lifecycle.get('request_id') and lifecycle.get('attempt_id'):
                return False  # executor completion requires the current check receipt
            # A typed source may close its own episode directly when no
            # executor attempt was ever admitted.  The server still requires
            # a newer source observation below; the request created by
            # observe_degraded remains available for verifiers that use the
            # check-result route instead.
            observed, latest = event.get('observed_at'), source_event.get('observed_at')
            if lifecycle and lifecycle.get('latest_observed_at') is not None:
                latest = lifecycle['latest_observed_at']
            if latest is not None:
                return (isinstance(observed, (int, float)) and not isinstance(observed, bool)
                        and math.isfinite(observed) and isinstance(latest, (int, float))
                        and not isinstance(latest, bool) and math.isfinite(latest) and observed > latest)
            # Legacy delivery has no causal clock: a repeated degradation is ambiguous.
            return not lifecycle or lifecycle['generation'] == 1
        return False

    def _audit(self, incident_id: str | None, event_type: str, actor: str | None, payload: Mapping[str, Any]) -> None:
        """Record an immutable state transition for later human and machine audit."""
        self._connection.execute(
            "INSERT INTO audit_events(id, incident_id, type, actor, payload_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (uuid.uuid4().hex, incident_id, event_type, actor, json.dumps(payload, ensure_ascii=False, sort_keys=True), time.time()),
        )

    @staticmethod
    def _row(row: sqlite3.Row | None) -> dict[str, Any] | None:
        """Convert a SQLite row to a JSON-safe dictionary, preserving nulls."""
        return dict(row) if row is not None else None

    @staticmethod
    def _human_request_result(row: sqlite3.Row) -> dict[str, Any]:
        """Convert one durable human request row to its JSON-safe API shape."""
        result = dict(row)
        result["schema"] = "ask_human.response.v1"
        result["choices"] = json.loads(str(result.pop("choices_json")))
        result["allowed_actors"] = json.loads(str(result.pop("allowed_actors_json")))
        result["progress"] = json.loads(result.pop("progress_json") or "null")
        task_context = result.pop("task_context_json", None)
        if task_context:
            context = json.loads(str(task_context))
            result["task_decision"] = {
                "task_ref": context.get("task_ref"), "purpose": context.get("purpose"),
                "version": context.get("version"),
                "reference": {
                    "request_id": context.get("task_decision_ref") or result.get("task_decision_ref"),
                    "request_hash": result.pop("task_input_sha256", None),
                    "purpose": context.get("purpose"),
                    "version": context.get("version"),
                },
                "continuation": context.get("continuation"),
                "notification_state": result.pop("task_notification_state", "queued"),
                "notified_at": result.pop("task_notified_at", None),
                "deadline_at": result.pop("task_deadline_at", None),
                "source": result.pop("task_decision_source", None),
                "value": result.pop("task_decision_value", None),
                "actor": result.pop("task_decision_actor", None),
                "decided_at": result.pop("task_decided_at", None),
                "evidence": json.loads(result.pop("task_decision_evidence_json", "null") or "null"),
                "control_state": result.pop("task_control_state", "clear"),
                "control_kind": result.pop("task_control_kind", None),
                "control_id": result.pop("task_control_id", None),
                "control_epoch": result.pop("task_control_epoch", 0),
                "control_requested_at": result.pop("task_control_requested_at", None),
                "control_lease_until": result.pop("task_control_lease_until", None),
                "control_ack_ref": result.pop("task_control_ack_ref", None),
                "control_ack_epoch": result.pop("task_control_ack_epoch", None),
                "control_ack_at": result.pop("task_control_ack_at", None),
                "control_effects": json.loads(result.pop("task_control_effects_json", "[]") or "[]"),
                "resume_ref": result.pop("task_resume_ref", None),
                "resumed_at": result.pop("task_resumed_at", None),
                "late_instructions": json.loads(result.pop("task_late_instructions_json", "[]") or "[]"),
            }
            result.pop("task_decision_ref", None)
        else:
            for name in ("task_input_sha256", "task_notification_state", "task_notified_at", "task_deadline_at",
                         "task_decision_source", "task_decision_value", "task_decision_actor", "task_decided_at",
                         "task_decision_evidence_json", "task_decision_ref", "task_control_state", "task_control_kind", "task_control_id",
                         "task_control_epoch", "task_control_requested_at", "task_control_ack_ref",
                         "task_control_lease_until",
                         "task_control_ack_epoch", "task_control_ack_at", "task_control_effects_json",
                         "task_resume_ref", "task_resumed_at", "task_late_instructions_json"):
                result.pop(name, None)
        if result.get("kind") == "secret":
            result["result_ref"] = result.get("response_result_ref") or NotificationCenter._selection_result_ref(
                str(result["request_id"]), result.get("response_value"), str(result.get("response_actor") or ""))
            result["response_value"] = None
        return result

    def _human_request_row(self, token: str, request_id: str) -> sqlite3.Row:
        """Load and authorize one human request; raises ValidationError when absent."""
        row = self._connection.execute(
            "SELECT * FROM human_requests WHERE request_id=? OR task_decision_ref=? LIMIT 1",
            (request_id, request_id),
        ).fetchone()
        if row is None:
            if token not in self._tokens:
                raise AuthorizationError("invalid bearer token")
            raise ValidationError("human request not found")
        self._scope(token, str(row["project"]))
        return row

    def _expire_human_request(self, row: sqlite3.Row) -> sqlite3.Row:
        """Persist expiry for an overdue pending request and return its current row.

        A question bound to a native session is owned by the Agent Herder
        pending gate, so time alone never expires it here. An independently
        closed incident explicitly withdraws its unanswered question.
        """
        if row['state'] == 'pending' and row['kind'] == 'user' and self._human_request_incident_closed(row):
            self._connection.execute("UPDATE human_requests SET state='cancelled',cancelled_at=?,cancelled_by='incident-closure' "
                                     "WHERE request_id=? AND state='pending'", (time.time(), row['request_id']))
            self._audit(str(row['incident_id']), 'native_question_withdrawn', 'incident-closure',
                        {'request_id': row['request_id'], 'reason': 'Связанный инцидент закрыт независимой проверкой'})
            return self._connection.execute('SELECT * FROM human_requests WHERE request_id=?', (row['request_id'],)).fetchone()
        expires_at = row["expires_at"]
        if "native_harness" in row.keys() and row["native_harness"]:
            return row
        if row["state"] == "pending" and expires_at is not None and float(expires_at) <= time.time():
            self._connection.execute("UPDATE human_requests SET state = 'expired' WHERE request_id = ? AND state = 'pending'", (row["request_id"],))
            row = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (row["request_id"],)).fetchone()
        return row

    def _human_request_incident_closed(self, row: Mapping[str, Any]) -> bool:
        incident_id = row['incident_id']
        if not incident_id:
            return False
        incident = self._connection.execute('SELECT state FROM incidents WHERE id=?', (incident_id,)).fetchone()
        return bool(incident and incident['state'] == 'resolved')

    def create_task_decision_request(self, token: str, mandate: Mapping[str, Any]) -> dict[str, Any]:
        """Create through the private verified task-decision adapter seam."""
        return self.task_decisions.create_request(token, mandate)

    def get_task_decision_request(self, token: str, task_decision_ref: str) -> dict[str, Any]:
        """Resolve the public task reference to its one canonical human request row."""
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM human_requests WHERE task_decision_ref=? OR request_id=? LIMIT 1",
                (str(task_decision_ref), str(task_decision_ref)),
            ).fetchone()
            if row is None or not row["task_context_json"]:
                if token not in self._tokens:
                    raise AuthorizationError("invalid bearer token")
                raise ValidationError("task decision not found")
            self._scope(token, str(row["project"]))
            return self._human_request_result(self._expire_human_request(row))

    def create_human_request(
        self, token: str, request: Mapping[str, Any], *,
        _task_context: Mapping[str, Any] | None = None, _task_input_sha256: str | None = None,
        _task_writer: object | None = None,
    ) -> dict[str, Any]:
        """Validate and durably create one bounded AskHuman request."""
        if _task_context is not None and (
            self._task_decision_verifier is None or _task_writer is not self._task_decision_writer
        ):
            raise AuthorizationError("verified task mandate unavailable")
        if request.get("schema") != "ask_human.request.v1":
            raise ValidationError("unsupported human request schema")
        required = ("request_id", "project", "recipient", "mode", "message")
        missing = [name for name in required if not str(request.get(name) or "").strip()]
        if missing:
            raise ValidationError(f"missing required human request fields: {', '.join(missing)}")
        request_id = str(request["request_id"]).strip()
        project = str(request["project"]).strip()
        mode = str(request["mode"]).strip()
        if mode not in {"notify", "question", "choice"}:
            raise ValidationError("unsupported human request mode")
        self._scope(token, project)
        raw_choices = request.get("choices")
        choices: list[dict[str, str]] = []
        choice_label_limit = (
            _TASK_DECISION_CHOICE_LABEL_MAX if _task_context is not None
            else _HUMAN_REQUEST_CHOICE_LABEL_MAX
        )
        if mode == "choice":
            if not isinstance(raw_choices, list) or not 2 <= len(raw_choices) <= 4:
                raise ValidationError("choice requests require between two and four choices")
            seen_values: set[str] = set()
            for raw in raw_choices:
                if not isinstance(raw, Mapping):
                    raise ValidationError("human request choices must be objects")
                label = str(raw.get("label") or "").strip()
                value = str(raw.get("value") or "").strip()
                if (not label or not value or len(label) > choice_label_limit
                        or len(value) > 128 or value in seen_values):
                    raise ValidationError("human request choices require unique bounded label and value")
                seen_values.add(value)
                choices.append({"label": label, "value": value})
        elif raw_choices not in (None, []):
            raise ValidationError("choices are only allowed in choice mode")
        raw_actors = request.get("allowed_actors")
        if not isinstance(raw_actors, list) or not raw_actors:
            raise ValidationError("human request requires allowed actors")
        actors = [str(actor).strip() for actor in raw_actors]
        if any(not actor or len(actor) > 128 for actor in actors) or len(set(actors)) != len(actors):
            raise ValidationError("human request actors must be unique bounded values")
        expires_at = request.get("expires_at")
        expires = float(expires_at) if expires_at is not None else None
        recipient = str(request["recipient"]).strip()
        message = str(request["message"]).strip()[:4000]
        raw_native = request.get("native_target") if isinstance(request.get("native_target"), Mapping) else {}
        native = {
            "harness": str(raw_native.get("harness") or "").strip()[:32],
            "session_id": str(raw_native.get("session_id") or "").strip()[:512],
            "cwd": str(raw_native.get("cwd") or "").strip()[:4096],
        }
        if any(native.values()) and not all(native.values()):
            raise ValidationError("native_target requires harness, session_id, and cwd together")
        if native["harness"] and native["harness"] not in {"opencode", "codex", "claude", "zcode", "hermes", "fast-agent"}:
            raise ValidationError("native_target harness is not supported")
        if native["cwd"] and not os.path.isabs(native["cwd"]):
            raise ValidationError("native_target cwd must be an absolute path")
        kind = str(request.get("kind") or "user").strip().lower()
        if kind not in {"user", "secret"}:
            raise ValidationError("human request kind must be user or secret")
        if kind == "secret" and any(native.values()):
            # A secret is delivered by AskSecret as an opaque reference only.
            raise ValidationError("a secret request cannot bind a native session")
        raw_incident_id = request.get("incident_id")
        if raw_incident_id is not None and not isinstance(raw_incident_id, str):
            raise ValidationError("human request incident_id must be a string")
        incident_id = str(raw_incident_id or "").strip()[:128] or None
        if _task_context is not None and (
            mode != "choice" or expires is not None or incident_id is not None or any(native.values())
            or kind != "user" or not _task_input_sha256 or len(_task_input_sha256) != 64
        ):
            raise ValidationError("task decisions require an unbound, non-expiring question and verified source")
        task_decision_ref = str((_task_context or {}).get("task_decision_ref") or "").strip()
        if _task_context is not None and not re.fullmatch(r"td-[0-9a-f]{40}", task_decision_ref):
            raise ValidationError("task decision requires its stable Board reference")
        if incident_id is None and native['session_id'] and kind == 'user':
            with self._lock:
                existing_binding = self._connection.execute('SELECT incident_id FROM human_requests WHERE request_id=?', (request_id,)).fetchone()
                matches = self._connection.execute(
                    "SELECT DISTINCT incident_id FROM events WHERE event_type IN "
                    "('health.diagnosis_session_started','health.orchestrator_session_started','health.remediation_session_started') "
                    "AND json_extract(payload_json,'$.harness')=? AND json_extract(payload_json,'$.session_id')=?",
                    (native['harness'], native['session_id']),
                ).fetchall()
            if existing_binding:
                incident_id = existing_binding['incident_id']
            elif len(matches) == 1:
                incident_id = str(matches[0]['incident_id'])
            elif len(matches) > 1:
                raise ValidationError('native question matches multiple incidents; incident_id is required')
        if incident_id is not None:
            if self.get_incident(incident_id) is None:
                raise ValidationError("human request incident not found")
        raw_original_text = request.get("original_text")
        if raw_original_text is not None and not isinstance(raw_original_text, str):
            raise ValidationError("human request original_text must be a string")
        original_text = raw_original_text
        if original_text is not None and (not original_text or len(original_text.encode("utf-8")) > 100_000):
            raise ValidationError("human request original_text must be between 1 and 100000 UTF-8 bytes")

        def matches_existing(row: sqlite3.Row) -> bool:
            return (
                str(row["project"]) == project
                and str(row["recipient"]) == recipient
                and str(row["mode"]) == mode
                and str(row["message"]) == message
                and row["original_text"] == original_text
                and json.loads(str(row["choices_json"])) == choices
                and json.loads(str(row["allowed_actors_json"])) == actors
                and row["expires_at"] == expires
                and (row["incident_id"] if "incident_id" in row.keys() else None) == incident_id
                and (row["native_harness"] if "native_harness" in row.keys() else None) == (native["harness"] or None)
                and (row["native_session_id"] if "native_session_id" in row.keys() else None) == (native["session_id"] or None)
                and (row["native_cwd"] if "native_cwd" in row.keys() else None) == (native["cwd"] or None)
                and (row["kind"] if "kind" in row.keys() else "user") == kind
                and (row["task_context_json"] if "task_context_json" in row.keys() else None)
                    == (json.dumps(_task_context, ensure_ascii=False, sort_keys=True, separators=(",", ":")) if _task_context is not None else None)
                and (row["task_decision_ref"] if "task_decision_ref" in row.keys() else None)
                    == (task_decision_ref or None)
                and (row["task_input_sha256"] if "task_input_sha256" in row.keys() else None) == _task_input_sha256
            )

        now = time.time()
        with self._lock, self._connection:
            existing = self._connection.execute(
                "SELECT * FROM human_requests WHERE request_id = ?", (request_id,)
            ).fetchone()
            if existing is not None:
                if not matches_existing(existing):
                    raise ValidationError("human request idempotency conflict")
                result = self._human_request_result(self._expire_human_request(existing))
                result["idempotent"] = True
                return result
            try:
                self._connection.execute(
                    "INSERT INTO human_requests(request_id, project, recipient, mode, message, original_text, choices_json, allowed_actors_json, state, created_at, expires_at, incident_id, native_harness, native_session_id, native_cwd, kind, task_context_json, task_decision_ref, task_input_sha256, task_notification_state)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (request_id, project, recipient, mode, message, original_text, json.dumps(choices, ensure_ascii=False), json.dumps(actors, ensure_ascii=False), now, expires, incident_id, native["harness"] or None, native["session_id"] or None, native["cwd"] or None, kind,
                     json.dumps(_task_context, ensure_ascii=False, sort_keys=True, separators=(",", ":")) if _task_context is not None else None,
                     task_decision_ref or None, _task_input_sha256,
                     "queued" if _task_context is not None else "not_applicable"),
                )
            except sqlite3.IntegrityError as error:
                existing = self._connection.execute(
                    "SELECT * FROM human_requests WHERE request_id = ?", (request_id,)
                ).fetchone()
                if existing is None or not matches_existing(existing):
                    raise ValidationError("human request idempotency conflict") from error
                result = self._human_request_result(self._expire_human_request(existing))
                result["idempotent"] = True
                return result
            if kind == 'user' and mode in {'question', 'choice'} and native['session_id']:
                self._connection.execute('INSERT OR IGNORE INTO question_phone_calls '
                    '(request_id,attempt_id,created_at,next_attempt_at) VALUES (?,?,?,?)',
                    (request_id, str(uuid.uuid4()), now, now + 60))
            row = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (request_id,)).fetchone()
            result = self._human_request_result(self._expire_human_request(row))
            result["idempotent"] = False
            return result

    def human_request_result_receipt(self, token: str, request_id: str) -> dict[str, Any]:
        """Return the canonical answer reference for a resumed session.

        The stored answer is returned only for an ordinary question or choice.
        A secret request exposes its opaque reference alone, so a resumed turn
        can never read a secret payload.
        """
        with self._lock:
            request = self.human_request_producer_view(self._human_request_result(self._human_request_row(token, request_id)))
            canonical_request_id = str(request["request_id"])
            completion = self.human_request_completion(canonical_request_id)
        value = request.get("response_value")
        kind = str(request.get("kind") or "user")
        task_decision = request.get("task_decision") if isinstance(request.get("task_decision"), Mapping) else {}
        task_target = task_decision.get("continuation") if isinstance(task_decision.get("continuation"), Mapping) else {}
        receipt = {
            "schema": "ask_human.result.v1",
            "request_id": canonical_request_id,
            "state": str(request["state"]),
            "kind": kind,
            "result_ref": (completion.get("result_ref") or request.get("response_result_ref")
                           or request.get("result_ref") or self._selection_result_ref(
                               str(request["request_id"]), value, str(request.get("response_actor") or ""))),
            "native": {
                "harness": str(request.get("native_harness") or task_target.get("harness") or ""),
                "session_id": str(request.get("native_session_id") or task_target.get("session_id") or ""),
                "cwd": str(request.get("native_cwd") or task_target.get("cwd") or ""),
            },
        }
        if kind == "secret":
            receipt["answer"] = None
            receipt["answer_withheld"] = "secret requests return only an opaque reference"
        else:
            receipt["answer"] = value
        if task_decision:
            completion_state = str(completion.get("state") or "not_attempted")
            has_herder_receipt = bool(
                completion.get("registry_request_id") and completion.get("herder_idempotency_key")
                and completion.get("herder_receipt") and completion.get("herder_input_id")
            )
            if completion.get("registry_request_id"):
                continuation_state = "accepted" if completion_state == "sent" and has_herder_receipt else (
                    "queued" if completion_state in {"pending", "retryable"} else
                    "unknown" if completion_state in {"sending", "sent", "unknown"} else completion_state
                )
            else:
                continuation_state = completion_state
            continuation = {
                "state": continuation_state,
                "status": continuation_state,
                "request_id": completion.get("registry_request_id"),
                "result_ref": receipt["result_ref"],
                "idempotency_key": completion.get("herder_idempotency_key"),
                "receipt": completion.get("herder_receipt"),
                "input_id": completion.get("herder_input_id"),
                "target": {
                    key: task_target.get(key)
                    for key in ("harness", "session_id", "cwd", "input_id", "job_id")
                    if task_target.get(key) is not None
                },
            }
            receipt["continuation"] = continuation
        return receipt

    @staticmethod
    def _selection_result_ref(request_id: str, value: Any, actor: str) -> str:
        """A deterministic RFC UUID accepted by Herder's strict UUID gate."""
        return str(uuid.uuid5(uuid.NAMESPACE_URL, f"noticeplace:human-answer:{request_id}:{value or ''}:{actor}"))

    @staticmethod
    def _legacy_selection_result_ref(request_id: str, value: Any, actor: str) -> str:
        """Only for freezing historical published references during migration."""
        digest = hashlib.sha256(f"{request_id}:{value or ''}:{actor}".encode()).hexdigest()
        return f"{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:32]}"

    def get_human_request(self, token: str, request_id: str) -> dict[str, Any]:
        """Return the stable current state of one authorized human request."""
        with self._lock, self._connection:
            result = self.human_request_producer_view(self._human_request_result(
                self._expire_human_request(self._human_request_row(token, request_id))))
            phone_call = self.question_phone_status(request_id)
            if phone_call is not None:
                result['phone_call'] = phone_call
            return result

    def question_phone_status(self, request_id: str) -> dict[str, str] | None:
        """Expose the call lifecycle without identities, transcripts, or provider data."""
        with self._lock:
            row = self._connection.execute('SELECT state,reason FROM question_phone_calls WHERE request_id=?',
                                           (str(request_id),)).fetchone()
        return {'state': str(row['state']), 'reason': str(row['reason'] or '')} if row else None

    @staticmethod
    def human_request_producer_view(request: Mapping[str, Any]) -> dict[str, Any]:
        """Keep a selected analysis non-actionable until Telegram confirms acceptance."""
        result = dict(request)
        pending = not result.get("native_harness") and (bool(result.get("progress_delivery_pending")) or (
            result.get("state") == "resolved" and result.get("response_value") == "deep_analysis"
            and result.get("telegram_progress_confirmed_at") is None))
        if pending or result.get("response_value") == "deep_analysis" or "progress_delivery_pending" in result:
            result["progress_delivery_pending"] = pending
        if pending:
            result.update(state="pending", response_value=None, response_actor=None, resolved_at=None)
        return result

    def confirm_human_request_progress_card(self, request_id: str) -> dict[str, Any]:
        """Record the in-process adapter's successful original-card edit receipt."""
        with self._lock, self._connection:
            row = self._connection.execute("SELECT * FROM human_requests WHERE request_id=?", (request_id,)).fetchone()
            if row is None or row["state"] != "resolved" or row["response_value"] != "deep_analysis":
                raise ValidationError("progress receipt requires a selected deep_analysis request")
            if not row["telegram_chat_id"] or not row["telegram_message_id"]:
                raise ValidationError("progress receipt requires the original Telegram card")
            self._connection.execute(
                "UPDATE human_requests SET telegram_progress_confirmed_at = ? WHERE request_id = ? AND telegram_progress_confirmed_at IS NULL",
                (time.time(), request_id),
            )
            return self._human_request_result(self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (request_id,)).fetchone())

    def human_request_ids(self, limit: int = 200) -> list[str]:
        """Bounded candidate list for resolving a compact Telegram callback."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT request_id FROM human_requests ORDER BY created_at DESC LIMIT ?",
                (max(1, min(500, int(limit))),),
            ).fetchall()
        return [str(row["request_id"]) for row in rows]

    def get_human_request_from_telegram(self, request_id: str) -> dict[str, Any]:
        """Read one request for the signed, allowlisted in-process Telegram poller."""
        with self._lock, self._connection:
            row = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (request_id,)).fetchone()
            if row is None:
                raise ValidationError("human request not found")
            result = self._human_request_result(self._expire_human_request(row))
            phone_call = self.question_phone_status(request_id)
            if phone_call is not None:
                result['phone_call'] = phone_call
            return result

    def list_human_requests(self, token: str, state: str = "pending", limit: int = 20) -> list[dict[str, Any]]:
        """List the caller's open questions with bounded, human-readable content.

        A phone or agent needs the question text, its options, and the exact
        native session the answer continues. Only the caller's own project
        scope is queried; a wildcard token sees every project it may already
        act on.
        """
        safe_state = str(state or "pending").strip()[:32]
        if safe_state not in {"pending", "resolving", "resolved", "cancelled", "expired"}:
            raise ValidationError("unsupported human request state filter")
        bounded_limit = max(1, min(50, int(limit)))
        project = str(self._token_scope(token).get("project") or "")
        if not project:
            return []
        with self._lock:
            if project == "*":
                rows = self._connection.execute(
                    "SELECT * FROM human_requests WHERE state = ? ORDER BY created_at DESC LIMIT ?",
                    (safe_state, bounded_limit),
                ).fetchall()
            else:
                rows = self._connection.execute(
                    "SELECT * FROM human_requests WHERE project = ? AND state = ? ORDER BY created_at DESC LIMIT ?",
                    (project, safe_state, bounded_limit),
                ).fetchall()
        return [self._pending_question_view(self._expire_human_request(row)) for row in rows]

    def _pending_question_view(self, row: sqlite3.Row) -> dict[str, Any]:
        """Bound one question to what a resolver may read and answer.

        The stored answer, the attached document, and any original analysis text
        never appear here, so a phone read cannot leak a secret payload.
        """
        from .health_workflow import sanitize_bounded_text

        choices = json.loads(str(row["choices_json"]))
        keys = row.keys()
        incident_id = str(row["incident_id"] or "") if "incident_id" in keys else ""
        native: dict[str, Any] = {}
        stored_harness = str(row["native_harness"] or "") if "native_harness" in keys else ""
        stored_session = str(row["native_session_id"] or "") if "native_session_id" in keys else ""
        if stored_harness and stored_session:
            native = {"harness": stored_harness, "session_id": stored_session,
                      "cwd": str(row["native_cwd"] or "") if "native_cwd" in keys else "",
                      "session_url": "", "source": "request_binding"}
        if incident_id and not native:
            session = self.latest_health_agent_session(incident_id)
            if session:
                native = {
                    "harness": str(session.get("harness") or "")[:32],
                    "session_id": str(session.get("session_id") or "")[:128],
                    "session_url": str(session.get("session_url") or "")[:512],
                    "cwd": "", "source": "incident_session",
                }
        result = {
            "schema": "ask_human.pending.v1",
            "request_id": str(row["request_id"]),
            "project": str(row["project"]),
            "mode": str(row["mode"]),
            "state": str(row["state"]),
            "created_at": float(row["created_at"]),
            "expires_at": float(row["expires_at"]) if row["expires_at"] is not None else None,
            "incident_id": incident_id,
            "message": sanitize_bounded_text(row["message"], 400),
            "choices": [{"value": str(choice.get("value") or "")[:128], "label": str(choice.get("label") or "")[:80]}
                        for choice in choices if isinstance(choice, dict)],
            "native": native,
            "telegram_bound": bool(row["telegram_chat_id"] and row["telegram_message_id"]),
        }
        phone_call = self.question_phone_status(str(row["request_id"]))
        if phone_call is not None:
            result['phone_call'] = phone_call
        return result

    def bind_human_request_message(
        self, token: str, request_id: str, chat_id: str, message_id: int,
        *, observed_at: float | None = None,
    ) -> dict[str, Any]:
        """Bind one sent Telegram message once for callbacks and delivery proof."""
        chat_id = str(chat_id).strip()
        if not chat_id or not isinstance(message_id, int) or message_id <= 0:
            raise ValidationError("valid Telegram chat and message ids are required")
        if (observed_at is not None and
                (isinstance(observed_at, bool) or not isinstance(observed_at, (int, float))
                 or not math.isfinite(float(observed_at)) or float(observed_at) <= 0)):
            raise ValidationError("valid notification receipt timestamp is required")
        with self._lock, self._connection:
            row = self._expire_human_request(self._human_request_row(token, request_id))
            request_id = str(row["request_id"])
            if observed_at is not None and not row["task_context_json"]:
                raise ValidationError("receipt timestamp is only valid for task decisions")
            existing_chat_id = str(row["telegram_chat_id"] or "")
            existing_message_id = row["telegram_message_id"]
            if existing_chat_id or existing_message_id is not None:
                if existing_chat_id == chat_id and existing_message_id == message_id:
                    return self._human_request_result(row)
                raise ValidationError("human request Telegram message is already bound")
            update = self._connection.execute(
                "UPDATE human_requests SET telegram_chat_id = ?, telegram_message_id = ? WHERE request_id = ? AND telegram_chat_id IS NULL AND telegram_message_id IS NULL",
                (chat_id, message_id, request_id),
            )
            current = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (request_id,)).fetchone()
            if update.rowcount != 1:
                if str(current["telegram_chat_id"] or "") == chat_id and current["telegram_message_id"] == message_id:
                    return self._human_request_result(current)
                raise ValidationError("human request Telegram message is already bound")
            if current["task_context_json"]:
                self.task_decisions.record_notification_success(request_id, observed_at=observed_at)
                current = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (request_id,)).fetchone()
            return self._human_request_result(current)

    def bind_human_request_document(
        self, token: str, request_id: str, message_id: int, file_id: str | None = None
    ) -> dict[str, Any]:
        """Persist one confirmed Telegram document receipt without permitting replacement."""
        if not isinstance(message_id, int) or message_id <= 0:
            raise ValidationError("valid Telegram document message id is required")
        if file_id is not None and (not isinstance(file_id, str) or not file_id or len(file_id) > 512):
            raise ValidationError("Telegram document file id must be a bounded string")
        with self._lock, self._connection:
            row = self._expire_human_request(self._human_request_row(token, request_id))
            existing_message_id = row["telegram_document_message_id"]
            if existing_message_id is not None:
                existing_file_id = row["telegram_document_file_id"]
                if existing_message_id == message_id and (
                    file_id is None or existing_file_id == file_id
                ):
                    return self._human_request_result(row)
                raise ValidationError("human request Telegram document is already bound")
            update = self._connection.execute(
                "UPDATE human_requests SET telegram_document_message_id = ?, telegram_document_file_id = ?, telegram_document_state = 'sent' WHERE request_id = ? AND telegram_document_message_id IS NULL",
                (message_id, file_id, request_id),
            )
            current = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (request_id,)).fetchone()
            if update.rowcount != 1:
                if current["telegram_document_message_id"] == message_id:
                    return self._human_request_result(current)
                raise ValidationError("human request Telegram document is already bound")
            return self._human_request_result(current)

    def enrich_human_request_original(self, token: str, request_id: str, original_text: str, actor: str = "operator") -> dict[str, Any]:
        """Attach a verified original to a sent legacy card without changing its decision."""
        if not isinstance(original_text, str) or not original_text or len(original_text.encode("utf-8")) > 100_000:
            raise ValidationError("human request original_text must be between 1 and 100000 UTF-8 bytes")
        with self._lock, self._connection:
            row = self._expire_human_request(self._human_request_row(token, request_id))
            if not row["telegram_chat_id"] or not isinstance(row["telegram_message_id"], int) or row["telegram_message_id"] <= 0:
                raise ValidationError("original backfill requires an existing Telegram card receipt")
            if row["original_text"] is not None:
                if row["original_text"] != original_text:
                    raise ValidationError("human request original text is already bound")
                return self._human_request_result(row)
            if row["telegram_document_state"] in {"sending", "uncertain"}:
                raise ValidationError("human request document outcome requires reconciliation")
            self._connection.execute(
                "UPDATE human_requests SET original_text=? WHERE request_id=? AND original_text IS NULL",
                (original_text, request_id),
            )
            self._audit(None, "human_request.original_enriched", str(actor)[:128], {
                "request_id": request_id, "original_bytes": len(original_text.encode("utf-8")),
                "original_sha256": hashlib.sha256(original_text.encode("utf-8")).hexdigest(),
            })
            return self._human_request_result(self._human_request_row(token, request_id))

    def reserve_human_request_document(self, token: str, request_id: str) -> bool:
        """Reserve one missing original document; unknown outcomes never get replayed."""
        with self._lock, self._connection:
            row = self._human_request_row(token, request_id)
            if row["telegram_document_message_id"] is not None:
                return False
            if row["telegram_document_state"] is not None:
                raise ValidationError("human request document outcome requires reconciliation")
            return self._connection.execute(
                "UPDATE human_requests SET telegram_document_state='sending' WHERE request_id=? AND telegram_document_message_id IS NULL AND telegram_document_state IS NULL",
                (request_id,),
            ).rowcount == 1

    def set_human_request_document_state(self, token: str, request_id: str, state: str) -> dict[str, Any]:
        """Record whether a required Telegram document is in flight or uncertain."""
        if state not in {"sending", "uncertain"}:
            raise ValidationError("unsupported Telegram document state")
        with self._lock, self._connection:
            row = self._expire_human_request(self._human_request_row(token, request_id))
            if row["telegram_document_message_id"] is not None:
                return self._human_request_result(row)
            self._connection.execute(
                "UPDATE human_requests SET telegram_document_state = ? WHERE request_id = ? AND telegram_document_message_id IS NULL",
                (state, request_id),
            )
            current = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (request_id,)).fetchone()
            return self._human_request_result(current)

    def _resolve_human_request_row(self, row: sqlite3.Row, actor: str, value: str, *,
                                   extra_allowed_actors: Collection[str] | None = None,
                                   verified_task_actor: bool = False,
                                   task_decision_evidence: Mapping[str, Any] | None = None,
                                   enforce_task_deadline: bool = False) -> dict[str, Any]:
        """Resolve an already selected row; caller owns the lock and transport trust."""
        if row["kind"] != "user":
            raise ValidationError("secret requests require AskSecret/SSS, not an ordinary answer")
        verified = {str(item).strip() for item in (extra_allowed_actors or []) if str(item).strip()}
        actors = json.loads(str(row["allowed_actors_json"]))
        if actor not in actors and actor not in verified:
            raise ValidationError("human response actor is not allowed")
        if (row["task_context_json"] and not verified_task_actor
                and not self.task_decisions.actor_allowed_now(str(row["request_id"]), actor)):
            raise AuthorizationError("current task actor policy does not allow this decision")
        if row["state"] == "resolved":
            if row["response_actor"] == actor and row["response_value"] == value:
                return self._human_request_result(row)
            raise ValidationError("human request already resolved")
        if row["state"] != "pending":
            raise ValidationError(f"human request is {row['state']}")
        if row["mode"] == "notify":
            raise ValidationError("notification requests cannot be resolved")
        choices = json.loads(str(row["choices_json"]))
        if row["mode"] == "choice" and value not in {choice["value"] for choice in choices}:
            raise ValidationError("human response is not a valid choice")
        resolved_at = time.time()
        if row["task_context_json"]:
            if row["task_notification_state"] != "sent" or not self.task_decisions.control_gate_open(row):
                raise ValidationError("task continuation is not available before receipt and control reconciliation")
            evidence_body = dict(task_decision_evidence or {
                "source": "human", "actor": actor,
                "answer_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
            })
            evidence = json.dumps(evidence_body,
                                  sort_keys=True, separators=(",", ":"))
            deadline_predicate = " AND task_deadline_at>?" if enforce_task_deadline else ""
            deadline_parameters = (resolved_at,) if enforce_task_deadline else ()
            update = self._connection.execute(
                "UPDATE human_requests SET state='resolved', response_value=?, response_actor=?, resolved_at=?, "
                "response_result_ref=?, task_decision_source='human', task_decision_value=?, "
                "task_decision_actor=?, task_decided_at=?, task_decision_evidence_json=? "
                "WHERE request_id=? AND state='pending' AND task_decision_source IS NULL "
                "AND (task_control_state='clear' OR (task_control_state='acknowledged' AND task_control_kind='hold' AND task_resume_ref IS NOT NULL)) "
                "AND task_notification_state='sent'" + deadline_predicate,
                (value, actor, resolved_at, self._selection_result_ref(str(row["request_id"]), value, actor),
                 value, actor, resolved_at, evidence, row["request_id"], *deadline_parameters),
            )
        else:
            update = self._connection.execute(
                "UPDATE human_requests SET state = 'resolved', response_value = ?, response_actor = ?, resolved_at = ?,"
                " response_result_ref = ? WHERE request_id = ? AND state = 'pending'",
                (value, actor, resolved_at, self._selection_result_ref(str(row["request_id"]), value, actor), row["request_id"]),
            )
        current = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (row["request_id"],)).fetchone()
        if update.rowcount != 1:
            if current["state"] == "resolved" and current["response_actor"] == actor and current["response_value"] == value:
                return self._human_request_result(current)
            if (enforce_task_deadline and row["task_context_json"] and row["task_deadline_at"] is not None
                    and float(row["task_deadline_at"]) <= resolved_at):
                raise IdempotencyConflict("task answer arrived after its deadline")
            raise ValidationError(f"human request is {current['state']}")
        if value == "deep_analysis" and not row["native_harness"]:
            self._connection.execute(
                "UPDATE human_requests SET progress_json = ? WHERE request_id = ?",
                (json.dumps({"phase": "accepted", "message": "Принял, запускаю глубокий разбор…", "updated_at": resolved_at}, ensure_ascii=False), row["request_id"]),
            )
            current = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (row["request_id"],)).fetchone()
        result = self._human_request_result(current)
        self._enqueue_human_completion(result)
        return result

    def resolve_task_decision_from_board(
        self, token: str, task_decision_ref: str, proposal_ref: str,
    ) -> dict[str, Any]:
        """Win one canonical answer from an authenticated, current Board CAS proposal."""
        reference = str(task_decision_ref or "").strip()
        proposal = str(proposal_ref or "").strip()
        if not re.fullmatch(r"td-[0-9a-f]{40}", reference) or not proposal or len(proposal) > 128:
            raise IdempotencyConflict("task decision answer reference is invalid")
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT * FROM human_requests WHERE task_decision_ref=? AND task_context_json IS NOT NULL",
                (reference,),
            ).fetchone()
            if row is None:
                if token not in self._tokens:
                    raise AuthorizationError("invalid bearer token")
                raise ValidationError("task decision not found")
            self._scope(token, str(row["project"]))
            row = self._expire_human_request(row)
            canonical_request_id = str(row["request_id"])
            context = json.loads(str(row["task_context_json"]))
            if not isinstance(context, Mapping) or context.get("task_decision_ref") != reference:
                raise AuthorizationError("task decision binding is not current")
            evidence_before = json.loads(str(row["task_decision_evidence_json"] or "null") or "null")
            if row["state"] == "resolved" and isinstance(evidence_before, Mapping):
                if evidence_before.get("proposal_ref") != proposal:
                    raise IdempotencyConflict("task decision already has a different winning answer")
                return {
                    **self._human_request_result(row),
                    "task_decision_ref": reference,
                    "canonical_request_id": canonical_request_id,
                    "answer_status": "duplicate",
                    "answer_accepted": False,
                    "completion": self.human_request_completion(canonical_request_id),
                }
            if row["state"] != "pending" or row["task_decision_source"] is not None:
                raise IdempotencyConflict("task decision is no longer pending")
            if row["task_notification_state"] != "sent":
                raise ValidationError("task question has no confirmed Notice delivery receipt")
            if not self.task_decisions.control_gate_open(row):
                raise ValidationError("task answer is fenced by the current stop or hold")
            verified = self.task_decisions.verify_board_answer(context, reference, proposal)
            if not isinstance(verified, Mapping):
                raise IdempotencyConflict("current Board answer proposal is stale or conflicts with the canonical question")
            if verified.get("human_request_id") != canonical_request_id:
                raise IdempotencyConflict("Board answer belongs to another human request")
            actor = str(verified["actor"])
            value = str(verified["value"])
            if value in {"stop", "hold"}:
                control = self.task_decisions.request_control(
                    canonical_request_id, actor, value, "authenticated current Board answer",
                    verified_task_actor=True,
                )
                return {
                    **control,
                    "task_decision_ref": reference,
                    "canonical_request_id": canonical_request_id,
                    "answer_status": "control_requested",
                    "answer_accepted": False,
                    "control_requested": True,
                }
            deadline_at = row["task_deadline_at"]
            if deadline_at is None or not math.isfinite(float(deadline_at)):
                raise ValidationError("task question has no valid delivered-answer deadline")
            if float(deadline_at) <= time.time():
                raise IdempotencyConflict("task answer arrived after its deadline")
            evidence = {
                "source": "exmanager_board",
                "actor": actor,
                "answer_sha256": hashlib.sha256(value.encode("utf-8")).hexdigest(),
                "proposal_ref": proposal,
                "task_decision_ref": reference,
                "board_version": int(verified["card_version"]),
                "stop_epoch": str(verified["stop_epoch"]),
                "source_message_id": str(verified["source_message_id"]),
                "source_job_id": str(verified["source_job_id"]),
                "question_hash": str(verified["question_hash"]),
            }
            result = self._resolve_human_request_row(
                row, actor, value, extra_allowed_actors=[actor], verified_task_actor=True,
                task_decision_evidence=evidence, enforce_task_deadline=True,
            )
            completion = self.human_request_completion(canonical_request_id)
            if not completion:
                raise RuntimeError("task answer committed without its durable continuation receipt")
            return {
                **result,
                "task_decision_ref": reference,
                "canonical_request_id": canonical_request_id,
                "proposal_ref": proposal,
                "answer_status": "accepted",
                "answer_accepted": True,
                "completion": completion,
            }

    def update_human_request_progress(self, token: str, request_id: str, update: Mapping[str, Any]) -> dict[str, Any]:
        """Persist monotonic analysis progress for the original project/card only."""
        if set(update) - {"phase", "session_url", "message"}:
            raise ValidationError("progress accepts only phase, session_url and message")
        phases = {"accepted": 0, "running": 1, "completed": 2, "failed": 2}
        phase = update.get("phase")
        if not isinstance(phase, str) or phase not in phases:
            raise ValidationError("invalid human request progress phase")
        message = update.get("message")
        if message is not None and (not isinstance(message, str) or not message.strip() or len(message.encode("utf-16-le")) // 2 > 1500):
            raise ValidationError("progress message must contain between 1 and 1500 characters")
        session_url = update.get("session_url")
        if session_url is not None:
            if not isinstance(session_url, str) or len(session_url) > 1024 or any(ord(char) <= 32 for char in session_url):
                raise ValidationError("invalid Agent Herder session URL")
            parsed = urllib.parse.urlsplit(session_url)
            if (parsed.scheme != "https" or parsed.netloc != "agent.bezrabotnyi.com"
                    or parsed.path != "/" or parsed.query
                    or not re.fullmatch(r"/session/(?:[A-Za-z0-9._~:-]|%[0-9A-Fa-f]{2})+", parsed.fragment)):
                raise ValidationError("invalid Agent Herder session URL")
        with self._lock, self._connection:
            row = self._human_request_row(token, request_id)
            if row["state"] != "resolved" or row["response_value"] != "deep_analysis":
                raise ValidationError("progress requires a resolved deep_analysis request")
            if not row["telegram_chat_id"] or not row["telegram_message_id"]:
                raise ValidationError("progress requires the original Telegram card")
            if row["telegram_progress_confirmed_at"] is None and phase != "accepted":
                raise ValidationError("progress requires confirmed Telegram acceptance")
            previous = json.loads(row["progress_json"] or "null") or {"phase": "accepted"}
            previous_url = previous.get("session_url")
            if previous_url and session_url is not None and session_url != previous_url:
                raise ValidationError("human request session URL is immutable")
            if phases[phase] < phases[previous["phase"]]:
                # Session creation can finish after the result. Attach its link
                # exactly once without replaying an old phase or old message.
                if previous_url or session_url is None:
                    return self._human_request_result(row)
                phase, message = previous["phase"], previous.get("message")
            current = {"phase": phase, "message": message or previous.get("message"), "session_url": session_url or previous_url}
            if phase != previous["phase"] and message is None:
                current["message"] = None
            if previous["phase"] in {"completed", "failed"}:
                if any(current.get(key) != previous.get(key) for key in ("phase", "message")):
                    raise ValidationError("human request progress is terminal")
                if current.get("session_url") == previous_url:
                    return self._human_request_result(row)
            if any(current.get(key) != previous.get(key) for key in ("phase", "message", "session_url")):
                current["updated_at"] = time.time()
                self._connection.execute("UPDATE human_requests SET progress_json = ? WHERE request_id = ?", (json.dumps(current, ensure_ascii=False), request_id))
                self._audit(None, "human_request.progress", "producer", {"request_id": request_id, "project": row["project"], "phase": phase})
            return self._human_request_result(self._human_request_row(token, request_id))

    def resolve_human_request(self, token: str, request_id: str, actor: str, value: str) -> dict[str, Any]:
        """Resolve one request once, allowing idempotent replay of the same answer."""
        actor = str(actor).strip()
        value = str(value).strip()
        if not actor or not value or len(value) > 4000:
            raise ValidationError("human response actor and value are required")
        with self._lock, self._connection:
            row = self._expire_human_request(self._human_request_row(token, request_id))
            if row["task_context_json"]:
                if value in {"stop", "hold"}:
                    return self.task_decisions.request_control(request_id, actor, value, "authenticated task directive")
                if row["state"] != "pending" or not self.task_decisions.control_gate_open(row):
                    return self.task_decisions.record_late_instruction(request_id, actor, value)
            return self._resolve_human_request_row(row, actor, value)

    def resolve_human_request_from_telegram(self, request_id: str, actor: str, value: str) -> dict[str, Any]:
        """Resolve from the allowlisted in-process Telegram poller without a producer token."""
        actor = str(actor).strip()
        value = str(value).strip()
        if not actor or not value or len(value) > 4000:
            raise ValidationError("human response actor and value are required")
        with self._lock, self._connection:
            # Take the shared SQLite writer fence before reading incident state;
            # another center cannot resolve it between that read and admission.
            self._connection.execute(
                "UPDATE human_requests SET request_id=request_id WHERE request_id=? OR task_decision_ref=?",
                (request_id, request_id),
            )
            row = self._connection.execute(
                "SELECT * FROM human_requests WHERE request_id=? OR task_decision_ref=? LIMIT 1",
                (request_id, request_id),
            ).fetchone()
            if row is None:
                raise ValidationError("human request not found")
            if row["task_context_json"]:
                if value in {"stop", "hold"}:
                    return self.task_decisions.request_control(request_id, actor, value, "authenticated task directive")
                if row["state"] != "pending" or not self.task_decisions.control_gate_open(row):
                    return self.task_decisions.record_late_instruction(request_id, actor, value)
            return self._resolve_human_request_row(self._expire_human_request(row), actor, value)

    def human_request_for_reply(self, chat_id: str, message_id: int, actor: str) -> dict[str, Any] | None:
        """Find the question a Telegram reply answers, without resolving it yet."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM human_requests WHERE telegram_chat_id = ? AND telegram_message_id = ? "
                "AND mode = 'question' ORDER BY created_at DESC LIMIT 50",
                (str(chat_id), int(message_id)),
            ).fetchall()
            pending = [self._expire_human_request(row) for row in rows]
            pending = [row for row in pending if row['state'] == 'pending']
            if len(pending) > 1:
                raise ValidationError('Ответ неоднозначен: в этой карточке несколько открытых вопросов')
            row = pending[0] if pending else (rows[0] if rows else None)
            if row is None:
                return None
            if str(actor) not in json.loads(str(row["allowed_actors_json"])):
                raise ValidationError("human response actor is not allowed")
            return self._human_request_result(self._expire_human_request(row))

    def resolve_human_request_for_surface(self, request_id: str, actor: str, value: str, *,
                                          extra_allowed_actors: Collection[str] | None = None) -> dict[str, Any]:
        """Resolve one request from any surface, keeping the first accepted value.

        Telegram buttons, free-text replies, HTTP, and voice all use this, so a
        later conflicting answer can never replace the accepted one. A surface
        that verified an actor against its own explicit contract — such as a
        Matrix route that declares the room's senders — may pass that one
        verified actor as an extra allowed actor; the surface owns that proof.
        """
        actor = str(actor).strip()
        value = str(value).strip()
        if not actor or not value or len(value) > 4000:
            raise ValidationError("human response actor and value are required")
        verified = {str(item).strip() for item in (extra_allowed_actors or []) if str(item).strip()}
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE human_requests SET request_id=request_id WHERE request_id=? OR task_decision_ref=?",
                (request_id, request_id),
            )
            row = self._connection.execute(
                "SELECT * FROM human_requests WHERE request_id=? OR task_decision_ref=? LIMIT 1",
                (request_id, request_id),
            ).fetchone()
            if row is None:
                raise ValidationError("human request not found")
            if row["kind"] != "user":
                raise ValidationError("secret requests require AskSecret/SSS, not an ordinary answer")
            if actor not in json.loads(str(row["allowed_actors_json"])) and actor not in verified:
                raise ValidationError("human response actor is not allowed")
            if row["task_context_json"]:
                if value in {"stop", "hold"}:
                    controlled = self.task_decisions.request_control(request_id, actor, value, "authenticated task directive")
                    return {**controlled, "answer_accepted": False, "control_requested": True}
                if row["state"] != "pending" or not self.task_decisions.control_gate_open(row):
                    late = self.task_decisions.record_late_instruction(request_id, actor, value)
                    return {**late, "answer_accepted": False, "late_instruction_recorded": True}
            row = self._expire_human_request(row)
            closed = self._human_request_incident_closed(row)
            if row["state"] != "pending":
                result = self._human_request_result(row)
                if row["state"] == "resolved" and not closed:
                    self._enqueue_human_completion(result)
                return {**result, "answer_accepted": False, 'incident_closed': closed}
            return {**self._resolve_human_request_row(row, actor, value, extra_allowed_actors=verified), "answer_accepted": True}

    def resolve_human_reply_from_telegram(self, chat_id: str, message_id: int, actor: str, value: str) -> dict[str, Any] | None:
        """Resolve only a reply correlated to the exact sent Telegram question."""
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT * FROM human_requests WHERE telegram_chat_id = ? AND telegram_message_id = ? AND mode = 'question' ORDER BY created_at DESC LIMIT 1",
                (str(chat_id), message_id),
            ).fetchone()
            if row is None:
                return None
            return self._resolve_human_request_row(self._expire_human_request(row), str(actor).strip(), str(value).strip())

    def _enqueue_human_completion(self, request: Mapping[str, Any]) -> dict[str, Any]:
        """Durably record the native resume owed for one answered question.

        The row is written before any card rendering, so a card failure or a
        Herder outage can never lose the native continuation. Repeats reuse the
        same canonical result reference and never create a second row.
        """
        # Caller holds the answer transaction: no inner connection context may
        # commit the answer separately from its owed continuation.
        if request.get("kind", "user") != "user" or request.get("state") != "resolved":
            return {}
        request_id = str(request.get("request_id") or "")
        if request.get('incident_id') and self._human_request_incident_closed(request):
            return self.human_request_completion(request_id)
        harness = str(request.get("native_harness") or "")
        session_id = str(request.get("native_session_id") or "")
        cwd = str(request.get("native_cwd") or "")
        registry_request_id = ""
        task_row = self._connection.execute(
            "SELECT task_context_json FROM human_requests WHERE request_id=?", (request_id,)
        ).fetchone()
        task_context_raw = task_row["task_context_json"] if task_row is not None else None
        if task_context_raw and not (harness and session_id and cwd):
            try:
                task_context = json.loads(str(task_context_raw))
            except (TypeError, ValueError):
                task_context = {}
            target = task_context.get("continuation") if isinstance(task_context, Mapping) else None
            if isinstance(target, Mapping) and target.get("harness") == "opencode":
                registry_request_id = str(target.get("human_request_id") or "").strip()
                session_id = str(target.get("session_id") or "").strip()
                cwd = os.path.normpath(str(target.get("cwd") or "").strip())
                harness = "opencode"
                if (not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", registry_request_id)
                        or not session_id or len(session_id) > 512 or not cwd or not os.path.isabs(cwd)
                        or not target.get("project_id") or not target.get("input_id") or not target.get("job_id")):
                    return {}
        if not (request_id and harness and session_id and cwd):
            return {}
        actor = str(request.get("response_actor") or "")
        result_ref = str(request.get("response_result_ref") or self._selection_result_ref(
            request_id, request.get("response_value"), actor))
        now = time.time()
        with self._lock:
            existing = self._connection.execute(
                "SELECT * FROM human_request_completions WHERE request_id = ?", (request_id,)
            ).fetchone()
            if existing is not None:
                return {**dict(existing), "replayed": True}
            self._connection.execute(
                "INSERT INTO human_request_completions(request_id, result_ref, harness, session_id, cwd, actor,"
                " state, attempts, reason, next_attempt_at, card_next_attempt_at, created_at, updated_at, registry_request_id)"
                " VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, '', ?, ?, ?, ?, ?)",
                (request_id, result_ref, harness, session_id, cwd, actor[:128], now, now, now, now,
                 registry_request_id or None),
            )
            row = self._connection.execute(
                "SELECT * FROM human_request_completions WHERE request_id = ?", (request_id,)
            ).fetchone()
            return {**dict(row), "replayed": False}

    def human_request_completion(self, request_id: str) -> dict[str, Any]:
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM human_request_completions WHERE request_id = ?", (request_id,)).fetchone()
            return dict(row) if row is not None else {}

    def record_herder_completion_receipt(
        self, request_id: str, registry_request_id: str, idempotency_key: str,
        receipt: str, input_id: str,
    ) -> dict[str, Any]:
        """Attach a read-back Herder transport receipt to the existing outbox row."""
        values = tuple(str(value or "").strip() for value in
                       (registry_request_id, idempotency_key, receipt, input_id))
        if any(not value for value in values):
            raise ValidationError("Herder completion receipt is incomplete")
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT * FROM human_request_completions WHERE request_id=?", (str(request_id),)
            ).fetchone()
            if row is None or str(row["registry_request_id"] or "") != values[0]:
                raise ValidationError("Herder completion receipt request does not match the outbox")
            for column, value in (("herder_idempotency_key", values[1]),
                                  ("herder_receipt", values[2]), ("herder_input_id", values[3])):
                prior = str(row[column] or "")
                if prior and prior != value:
                    raise IdempotencyConflict("Herder completion receipt conflicts with the existing receipt")
            self._connection.execute(
                "UPDATE human_request_completions SET herder_idempotency_key=?, herder_receipt=?,"
                " herder_input_id=?, updated_at=? WHERE request_id=?",
                (values[1], values[2], values[3], now, str(request_id)),
            )
            current = self._connection.execute(
                "SELECT * FROM human_request_completions WHERE request_id=?", (str(request_id),)
            ).fetchone()
            return dict(current) if current is not None else {}

    def claim_human_completion(self, request_id: str) -> bool:
        """Fence concurrent HTTP/worker attempts before crossing the network.

        A process dying while sending leaves an unknown outcome, never a due
        retry. Only a definitive non-admission makes the row retryable again.
        """
        with self._lock, self._connection:
            return self._connection.execute(
                "UPDATE human_request_completions SET state = 'sending', updated_at = ?"
                " WHERE request_id = ? AND state IN ('pending', 'retryable') AND next_attempt_at <= ? "
                "AND NOT EXISTS (SELECT 1 FROM human_requests h JOIN incidents i ON i.id=h.incident_id "
                "WHERE h.request_id=human_request_completions.request_id AND i.state='resolved')",
                (time.time(), request_id, time.time()),
            ).rowcount == 1

    def reconcile_unadmitted_human_completion(
        self, token: str, request_id: str, result_ref: str, verified_herder_record: Mapping[str, Any],
        evidence_ref: str, actor: str,
    ) -> dict[str, Any]:
        """Operator-only explicit reconciliation after proven pre-admission failure.

        The operator supplies a freshly verified Herder registry receipt: the
        same pending request and target, with no attempt or answer admission.
        This seam is never called by the worker or by an ordinary answer. It
        preserves the canonical reference and audits the exact evidence.
        """
        evidence = str(evidence_ref or "").strip()
        actor = str(actor or "").strip()
        if not evidence or len(evidence) > 1024 or not actor or len(actor) > 128:
            raise ValidationError("reconciliation requires bounded operator identity and evidence")
        proof = verified_herder_record
        target = proof.get("target") if isinstance(proof.get("target"), Mapping) else {}
        if (proof.get("requestId") != request_id or proof.get("status") != "pending"
                or any(proof.get(field) for field in ("attemptId", "resultRef", "resolutionRef", "receipt", "resumeLeaseExpiresAt"))):
            raise ValidationError("reconciliation requires verified Herder pending with no admission attempt")
        with self._lock, self._connection:
            request = self._human_request_row(token, request_id)
            completion = self.human_request_completion(request_id)
            if (request["state"] != "resolved" or request["kind"] != "user" or not completion
                    or completion["result_ref"] != str(result_ref)
                    or str(target.get("agent") or target.get("harness") or "") != completion["harness"]
                    or target.get("sessionId") != completion["session_id"]
                    or target.get("cwd") != completion["cwd"]):
                raise ValidationError("reconciliation proof does not match the canonical question and native target")
            if completion["state"] != "unknown":
                raise ValidationError("only an unknown completion with proven non-admission can be reconciled")
            self._connection.execute(
                "UPDATE human_request_completions SET state='retryable', next_attempt_at=?, updated_at=?,"
                " reason='operator verified Herder pending before admission' WHERE request_id=? AND state='unknown'",
                (time.time() + 30, time.time(), request_id))
            self._audit(request_id, "human_completion.pre_admission_reconciled", actor, {
                "request_id": request_id, "result_ref": str(result_ref), "evidence_ref": evidence,
                "herder_status": "pending", "previous_state": "unknown",
            })
            return self.human_request_completion(request_id)

    def due_human_completion_cards(self, limit: int = 8) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM human_request_completions WHERE card_state IN ('pending', 'retryable')"
                " AND card_next_attempt_at <= ? ORDER BY card_next_attempt_at LIMIT ?",
                (time.time(), max(1, min(50, int(limit)))),
            ).fetchall()
            return [dict(row) for row in rows]

    def mark_human_completion_card(self, request_id: str, status: str) -> None:
        state = "sent" if status in {"marked", "already_marked", "skipped"} else "retryable"
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE human_request_completions SET card_state = ?, card_next_attempt_at = ? WHERE request_id = ?",
                (state, time.time() + 30, request_id))

    def due_human_completions(self, now: float | None = None, limit: int = 8) -> list[dict[str, Any]]:
        """Retryable native resumes waiting for the existing delivery worker."""
        moment = float(now if now is not None else time.time())
        with self._lock:
            rows = self._connection.execute(
                "SELECT * FROM human_request_completions WHERE state IN ('pending', 'retryable')"
                " AND next_attempt_at <= ? AND NOT EXISTS (SELECT 1 FROM human_requests h JOIN incidents i ON i.id=h.incident_id "
                "WHERE h.request_id=human_request_completions.request_id AND i.state='resolved') ORDER BY next_attempt_at LIMIT ?",
                (moment, max(1, min(50, int(limit)))),
            ).fetchall()
        return [dict(row) for row in rows]

    def mark_human_completion(self, request_id: str, state: str, reason: str = "", retry_in_seconds: float = 30) -> dict[str, Any]:
        """Record one delivery outcome for a durable native resume.

        ``sent`` is final, ``unknown`` is final because an unknown admission must
        never be replayed, and ``retryable`` is reserved for a definite
        unavailability that Herder itself reports as not accepted.
        """
        safe_state = str(state or "").strip()
        if safe_state not in {"sent", "retryable", "unknown"}:
            raise ValidationError("human completion state must be sent, retryable, or unknown")
        now = time.time()
        with self._lock, self._connection:
            self._connection.execute(
                "UPDATE human_request_completions SET state = ?, reason = ?, attempts = attempts + 1,"
                " next_attempt_at = ?, updated_at = ? WHERE request_id = ?",
                (safe_state, str(reason or "")[:200], now + max(5.0, float(retry_in_seconds)), now, str(request_id)),
            )
            row = self._connection.execute(
                "SELECT * FROM human_request_completions WHERE request_id = ?", (str(request_id),)
            ).fetchone()
        return dict(row) if row is not None else {}

    def human_request_is_bound(self, request_id: str) -> bool:
        """Whether one question is governed by the Agent Herder pending gate."""
        with self._lock:
            row = self._connection.execute(
                "SELECT native_harness FROM human_requests WHERE request_id = ?", (str(request_id),)
            ).fetchone()
        return bool(row is not None and row["native_harness"])

    def cancel_human_request(self, token: str, request_id: str, actor: str, reason: str | None = None) -> dict[str, Any]:
        """Cancel one pending request without changing any existing terminal state.

        A bound question is normally closed by Agent Herder; an explicit reason
        allows the Herder emergency exit, which is terminal and never resumes
        the native session.
        """
        actor = str(actor).strip() or "api"
        with self._lock, self._connection:
            row = self._expire_human_request(self._human_request_row(token, request_id))
            if row["native_harness"]:
                if not str(reason or "").strip():
                    raise ValidationError("a question bound to a native session is closed by Agent Herder, not cancelled here")
                self._audit(str(request_id), "native_question_withdrawn", actor, {"reason": str(reason)[:200]})
            if row["state"] != "pending":
                raise ValidationError(f"human request is {row['state']}")
            update = self._connection.execute(
                "UPDATE human_requests SET state = 'cancelled', cancelled_at = ?, cancelled_by = ? WHERE request_id = ? AND state = 'pending'",
                (time.time(), actor, request_id),
            )
            current = self._connection.execute("SELECT * FROM human_requests WHERE request_id = ?", (request_id,)).fetchone()
            if update.rowcount != 1:
                raise ValidationError(f"human request is {current['state']}")
            return self._human_request_result(current)

    @staticmethod
    def _is_operator_private_chat(chat_id: Any) -> bool:
        """Tell whether a Telegram chat is an operator's own chat.

        A private chat has the id of its user, so the ids that may press the
        buttons are exactly the private chats.
        """
        operators = re.split(r"[,;\s]+", os.environ.get("TELEGRAM_CALLBACK_ALLOWED_USER_IDS", ""))
        return str(chat_id) in {value.removeprefix("telegram:") for value in operators if value}

    @staticmethod
    def _reject_operator_private_chat(chat_id: Any) -> None:
        """Keep alerts in the operators' group, never in an operator's own chat."""
        if NotificationCenter._is_operator_private_chat(chat_id):
            raise ValidationError("telegram messages must go to a group chat, not to an operator's private chat")

    @staticmethod
    def _validate_consumer_policy(policy: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """Validate generic linked steps, while accepting the legacy policy shape."""
        if not isinstance(policy, list):
            raise ValidationError("consumer policy must be a list")
        if any(not isinstance(stage, Mapping) for stage in policy):
            raise ValidationError("consumer policy stages must be objects")
        generic = any("platform" in stage or "action" in stage or "previous_step_id" in stage for stage in policy)
        if generic:
            allowed = {
                ("telegram", "message"), ("telegram", "call"),
                ("matrix", "message"), ("matrix", "call"),
                ("whatsapp", "message"), ("whatsapp", "call"),
                ("vk", "message"),
                ("phone", "call"),
            }
            normalized: list[dict[str, Any]] = []
            seen: set[str] = set()
            for index, raw_stage in enumerate(policy, start=1):
                if not bool(raw_stage.get("enabled", True)):
                    raise ValidationError("generic consumer steps cannot be disabled")
                step_id = str(raw_stage.get("id") or raw_stage.get("step_id") or f"step-{index}")
                if not step_id or step_id in seen:
                    raise ValidationError("generic consumer step ids must be unique")
                seen.add(step_id)
                platform = str(raw_stage.get("platform") or "")
                action = str(raw_stage.get("action") or "")
                if (platform, action) not in allowed:
                    raise ValidationError("unsupported consumer platform/action")
                target = raw_stage.get("target", {})
                if not isinstance(target, Mapping):
                    raise ValidationError("consumer step target must be an object")
                if (platform, action) == ("telegram", "message"):
                    NotificationCenter._reject_operator_private_chat(target.get("chat_id"))
                interval = raw_stage.get("retry_interval_seconds")
                if isinstance(interval, bool) or not isinstance(interval, (int, float)) or interval <= 0:
                    raise ValidationError("consumer step requires positive retry_interval_seconds")
                repeats = raw_stage.get("max_repeats")
                if isinstance(repeats, bool) or not isinstance(repeats, int) or repeats < 1:
                    raise ValidationError("consumer step requires positive max_repeats")
                previous = raw_stage.get("previous_step_id")
                if previous is not None and not isinstance(previous, str):
                    raise ValidationError("previous_step_id must be a string")
                normalized.append({
                    "stage": index, "kind": f"{platform}.{action}", "enabled": True,
                    "target": dict(target), "step_id": step_id, "platform": platform,
                    "action": action, "previous_step_id": previous,
                    "retry_interval_seconds": float(interval), "max_repeats": repeats,
                    "generic": True,
                })
            roots = [step for step in normalized if step["previous_step_id"] is None]
            if len(roots) != 1:
                raise ValidationError("generic consumer policy requires exactly one root step")
            ids = {step["step_id"] for step in normalized}
            for step in normalized:
                previous = step["previous_step_id"]
                if previous is not None and previous not in ids:
                    raise ValidationError("previous_step_id must reference a policy step")
            children: dict[str, list[str]] = {step_id: [] for step_id in ids}
            for step in normalized:
                previous = step["previous_step_id"]
                if previous is not None:
                    children[previous].append(step["step_id"])
            if any(len(successors) > 1 for successors in children.values()):
                raise ValidationError("generic consumer policy must be one linear chain")
            visited: set[str] = set()
            current = roots[0]["step_id"]
            while current not in visited:
                visited.add(current)
                successors = children[current]
                if not successors:
                    break
                current = successors[0]
            if len(visited) != len(ids):
                raise ValidationError("generic consumer policy must be connected and acyclic")
            return normalized

        normalized = []
        active = [stage for stage in policy if bool(stage.get("enabled", True))]
        active_kinds = [str(stage.get("kind") or "") for stage in active]
        if active_kinds not in (["telegram", "phone"], ["telegram", "matrix", "phone"]):
            raise ValidationError("consumer policy requires telegram, optional matrix, then phone stages")
        for index, raw_stage in enumerate(policy, start=1):
            kind = str(raw_stage.get("kind") or "")
            enabled = bool(raw_stage.get("enabled", True))
            if kind not in ("telegram", "phone", "matrix", "whatsapp"):
                raise ValidationError("unsupported consumer target kind")
            if kind == "whatsapp":
                if enabled:
                    raise ValidationError("whatsapp is reserved and must remain disabled")
                normalized.append({"stage": index, "kind": kind, "enabled": False, "target": {}, "generic": False})
                continue
            if kind == "matrix":
                if not enabled:
                    normalized.append({"stage": index, "kind": kind, "enabled": False, "target": {}, "generic": False})
                    continue
                delay = raw_stage.get("delay_seconds")
                if isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay <= 0:
                    raise ValidationError("matrix stage requires positive delay_seconds")
                normalized.append({"stage": index, "kind": kind, "enabled": enabled, "target": {"delay_seconds": float(delay)}, "generic": False})
                continue
            if kind == "telegram":
                chat_id = raw_stage.get("chat_id")
                if isinstance(chat_id, bool) or not isinstance(chat_id, int):
                    raise ValidationError("telegram stage requires integer chat_id")
                NotificationCenter._reject_operator_private_chat(chat_id)
                topic_id = raw_stage.get("topic_id")
                if topic_id is not None and (isinstance(topic_id, bool) or not isinstance(topic_id, int)):
                    raise ValidationError("telegram topic_id must be an integer")
                target = {"chat_id": chat_id}
                if topic_id is not None:
                    target["topic_id"] = topic_id
            else:
                delay = raw_stage.get("delay_seconds")
                if isinstance(delay, bool) or not isinstance(delay, (int, float)) or delay <= 0:
                    raise ValidationError("phone stage requires positive delay_seconds")
                target = {"delay_seconds": float(delay)}
            normalized.append({"stage": index, "kind": kind, "enabled": enabled, "target": target, "generic": False})
        return normalized

    def _normalize_quiet_hours(self, quiet_hours: list[Mapping[str, Any]] | None) -> list[dict[str, Any]]:
        """Validate per-consumer quiet windows without introducing global policy."""
        raw_rules = list(self._default_quiet_hours) if quiet_hours is None else quiet_hours
        if not isinstance(raw_rules, list):
            raise ValidationError("consumer quiet_hours must be a list")
        normalized: list[dict[str, Any]] = []
        for raw in raw_rules:
            if not isinstance(raw, Mapping):
                raise ValidationError("consumer quiet-hour rules must be objects")
            start = str(raw.get("start") or "")
            end = str(raw.get("end") or "")
            if not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", start) or not re.fullmatch(r"(?:[01]\d|2[0-3]):[0-5]\d", end):
                raise ValidationError("consumer quiet-hour times must use HH:MM")
            timezone = str(raw.get("timezone") or "Europe/Moscow")
            try:
                ZoneInfo(timezone)
            except Exception as error:
                raise ValidationError("consumer quiet-hour timezone is invalid") from error
            suppress = raw.get("suppress", ["call"])
            if not isinstance(suppress, list) or not suppress or any(str(item) not in {"call", "message"} for item in suppress):
                raise ValidationError("consumer quiet-hour suppress must contain call or message")
            normalized.append({"start": start, "end": end, "timezone": timezone, "suppress": sorted({str(item) for item in suppress})})
        return normalized

    def create_consumer(
        self, project: str, name: str, policy: list[Mapping[str, Any]], max_severity: str = "critical", quiet_hours: list[Mapping[str, Any]] | None = None, operator_note: str | None = None
    ) -> dict[str, Any]:
        """Persist an operator-owned consumer and reveal its intake token once."""
        project = project.strip()
        name = name.strip()
        if not project or not name:
            raise ValidationError("consumer project and name are required")
        if max_severity not in SEVERITIES:
            raise ValidationError("unsupported consumer maximum severity")
        normalized_policy = self._validate_consumer_policy(policy)
        normalized_quiet_hours = self._normalize_quiet_hours(quiet_hours)
        normalized_note = str(operator_note or "").strip()
        if len(normalized_note) > 500:
            raise ValidationError("operator_note must be at most 500 characters")
        consumer_id = f"consumer_{uuid.uuid4().hex}"
        intake_token = f"nct_{uuid.uuid4().hex}{uuid.uuid4().hex}"
        token_hash = hashlib.sha256(intake_token.encode("utf-8")).hexdigest()
        fingerprint = token_hash[:12]
        now = time.time()
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO consumers(id, project, name, token_hash, token_fingerprint, max_severity, created_at, updated_at, quiet_hours_json, profile_type, profile_key, operator_note) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 'custom', NULL, ?)",
                (consumer_id, project, name, token_hash, fingerprint, max_severity, now, now, json.dumps(normalized_quiet_hours, sort_keys=True), normalized_note or None),
            )
            self._insert_consumer_policy(consumer_id, normalized_policy)
            self._audit(None, "consumer_created", "operator", {"consumer_id": consumer_id, "project": project})
        return {"id": consumer_id, "token_fingerprint": fingerprint, "intake_token": intake_token}

    def _insert_consumer_policy(self, consumer_id: str, policy: list[dict[str, Any]]) -> None:
        columns = ", ".join(_POLICY_STAGE_COLUMNS)
        placeholders = ", ".join("?" for _ in _POLICY_STAGE_COLUMNS)
        self._connection.executemany(
            f"INSERT INTO consumer_policy_stages({columns}) VALUES ({placeholders})",
            [
                (consumer_id, stage["stage"], stage["kind"], int(stage["enabled"]),
                 json.dumps(stage["target"], sort_keys=True), stage.get("step_id"), stage.get("platform"),
                 stage.get("action"), stage.get("previous_step_id"), stage.get("retry_interval_seconds"),
                 stage.get("max_repeats"))
                for stage in policy
            ],
        )

    def get_consumer(self, consumer_id: str, *, nested_targets: bool = False) -> dict[str, Any] | None:
        """Return metadata and one policy revision, with raw targets for the editor."""
        with self._lock:
            consumer = self._connection.execute(
                "SELECT id, project, name, token_fingerprint, max_severity, created_at, updated_at, "
                "quiet_hours_json, profile_type, profile_key, operator_note, policy_revision AS revision "
                "FROM consumers WHERE id = ?",
                (consumer_id,),
            ).fetchone()
            if consumer is None:
                return None
            result = dict(consumer)
            try:
                result["quiet_hours"] = json.loads(result.pop("quiet_hours_json") or "[]")
            except json.JSONDecodeError:
                result["quiet_hours"] = list(self._default_quiet_hours)
            result["profile_type"] = result.get("profile_type") or "custom"
            stages = self._connection.execute(
                "SELECT stage, kind, enabled, target_json, step_id, platform, action, previous_step_id, "
                "retry_interval_seconds, max_repeats FROM versioned_consumer_policy_stages "
                "WHERE consumer_id = ? AND revision = ? ORDER BY stage",
                (consumer_id, consumer["revision"]),
            ).fetchall()
            result["policy"] = []
            for row in stages:
                target = json.loads(row["target_json"])
                item = {"stage": row["stage"], "kind": row["kind"], "enabled": bool(row["enabled"])}
                if nested_targets:
                    item["target"] = target
                else:
                    item.update(target)
                if row["step_id"] is not None:
                    item.update({"id": row["step_id"], "step_id": row["step_id"], "platform": row["platform"], "action": row["action"], "retry_interval_seconds": row["retry_interval_seconds"], "max_repeats": row["max_repeats"]})
                    if row["previous_step_id"] is not None:
                        item["previous_step_id"] = row["previous_step_id"]
                result["policy"].append(item)
            return result

    def create_event(
        self, token: str, idempotency_key: str, event: Mapping[str, Any],
        request_meta: Mapping[str, Any] | None = None, *, _internal_consumer_id: str | None = None,
        _onboarding_consumer_id: str | None = None,
    ) -> dict[str, Any]:
        """Accept one event and schedule its initial Telegram delivery.

        Args:
            token: Project bearer token without the HTTP ``Bearer`` prefix.
            idempotency_key: Stable producer key for safe HTTP retries.
            event: ``notify.event.v1`` object.

        Returns:
            Event and incident identity plus the scheduled initial delivery.
        Raises:
            AuthorizationError: The producer token is not permitted.
            ValidationError: The input is incomplete or inconsistent.
        """
        if not idempotency_key.strip():
            raise ValidationError("Idempotency-Key is required")
        self._validate_event(event)
        if 'source_context' in event:
            from .source_context import normalize_source_context
            event = {**event, 'source_context':normalize_source_context(event['source_context'])}
        if _internal_consumer_id and token != self._STORE_TOKEN:
            raise AuthorizationError("internal delivery route requires store authority")
        if token == self._STORE_TOKEN:
            # Store-internal publication (executor launch-failure guard,
            # outcome digests): the store itself is the trusted principal.
            scope = {"project": str(event.get("project") or ""), "max_severity": "emergency"}
            if _internal_consumer_id:
                consumer = self._connection.execute("SELECT project FROM consumers WHERE id=?", (_internal_consumer_id,)).fetchone()
                if consumer is None or consumer['project'] != scope['project']:
                    raise AuthorizationError("internal delivery route project mismatch")
                scope['consumer_id'] = _internal_consumer_id
        else:
            scope = self._token(token, event)
        if _onboarding_consumer_id is not None and scope.get("consumer_id") != _onboarding_consumer_id:
            raise AuthorizationError("token is not bound to this consumer")
        if event.get("event_type") == CONNECTION_TEST_EVENT and _onboarding_consumer_id is None:
            raise ValidationError("connection test is an operator action")
        if scope.get('incident_role') == 'executor' and str(event.get('event_type') or '') in {'health.recovered', 'health.phase_changed', 'health.verification_recorded'}:
            raise AuthorizationError('executor credentials cannot publish source health authority')
        requested_agent_job = str(event.get("agent_job") or "")
        agent_job = self._effective_agent_job(event, scope)
        authorized_job = agent_job or requested_agent_job
        if authorized_job:
            allowed_jobs = scope.get("agent_jobs", [])
            if not isinstance(allowed_jobs, (list, tuple)) or authorized_job not in {str(value) for value in allowed_jobs}:
                raise AuthorizationError("token is not allowed to start this agent job")
        now = time.time()
        event_type = str(event.get("event_type") or event.get("kind") or "")[:128]
        producer = str(event.get("producer") or "")[:128] or None
        plugin = str(event.get("plugin") or "")[:128] or None
        correlation_id = str(event.get("correlation_id") or "")[:256] or None
        parent_event_id = str(event.get("parent_event_id") or "")[:128] or None
        parent_incident_id = str(event.get("parent_incident_id") or "")[:128] or None
        ingress = {str(key): str(value)[:512] for key, value in (request_meta or {}).items() if str(key) in {"peer_ip", "source_ip", "proxy_ip", "forwarded_for"}}
        payload_json = json.dumps(dict(event), ensure_ascii=False, sort_keys=True)
        consumer_id = str(scope.get("consumer_id") or "") or self._builtin_profile_for_event(event)
        # Existing SQLite events need no writer reservation. Keep guard,
        # lookup and response in one read snapshot; absent rows are rechecked
        # under the writer reservation below. Mesh retains its own context.
        with self._lock:
            if isinstance(self._connection, sqlite3.Connection):
                with self._receipt_lookup_snapshot():
                    self._reject_bound_progress_key(idempotency_key)
                    previous = self._connection.execute("SELECT event_id, incident_id, payload_json, payload_sha256 FROM events WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
                    if previous is not None:
                        return self._existing_create_event_reply(previous, payload_json, scope, _onboarding_consumer_id)
                if self._connection.in_transaction:
                    # An outer SQLite transaction belongs to its caller. Do
                    # not attempt a fresh write whose reservation/rollback we
                    # cannot own, or prematurely commit that outer transaction.
                    raise sqlite3.OperationalError("new event requires its own writer transaction")
        with self._lock, self._create_event_writer_context():
            self._reject_bound_progress_key(idempotency_key)
            previous = self._connection.execute("SELECT event_id, incident_id, payload_json, payload_sha256 FROM events WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if previous is not None:
                return self._existing_create_event_reply(previous, payload_json, scope, _onboarding_consumer_id)
            project, recipient, dedup_key = str(event["project"]), str(event["recipient"]), str(event["dedup_key"])
            if correlation_id and self._connection.execute(
                    "SELECT 1 FROM incident_discard_tombstones WHERE project=? AND recipient=? AND IFNULL(consumer_id,'')=IFNULL(?,'') AND dedup_key=? AND correlation_id=? LIMIT 1",
                    (project, recipient, consumer_id, dedup_key, correlation_id)).fetchone():
                raise ValidationError('historical episode was discarded')
            parent = None
            if parent_incident_id:
                parent = self._connection.execute("SELECT id, project, recipient FROM incidents WHERE id = ?", (parent_incident_id,)).fetchone()
                if parent is None or str(parent["project"]) != project or str(parent["recipient"]) != recipient:
                    raise ValidationError("parent_incident_id must reference an incident in the same project and recipient")
            if parent_event_id:
                parent_event = self._connection.execute("SELECT event_id, incident_id FROM events WHERE event_id = ?", (parent_event_id,)).fetchone()
                if parent_event is None or (parent is not None and str(parent_event["incident_id"]) != str(parent["id"])):
                    raise ValidationError("parent_event_id must reference the selected parent incident")
                if parent is None:
                    parent = self._connection.execute("SELECT id, project, recipient FROM incidents WHERE id = ?", (parent_event["incident_id"],)).fetchone()
                    if parent is None or str(parent["project"]) != project or str(parent["recipient"]) != recipient:
                        raise ValidationError("parent_event_id must reference an incident in the same project and recipient")
                parent_incident_id = str(parent["id"])
            episode_scoped = event_type.startswith("health.") and correlation_id is not None
            if episode_scoped:
                existing = self._connection.execute(
                    "SELECT id FROM incidents WHERE project = ? AND recipient = ? "
                    "AND IFNULL(consumer_id, '') = IFNULL(?, '') AND dedup_key = ? "
                    "AND correlation_id = ? AND state NOT IN ('resolved','discarded','closed_silent')",
                    (project, recipient, consumer_id, dedup_key, correlation_id),
                ).fetchone()
            else:
                existing = self._connection.execute(
                    "SELECT id FROM incidents WHERE project = ? AND recipient = ? "
                    "AND IFNULL(consumer_id, '') = IFNULL(?, '') AND dedup_key = ? AND state NOT IN ('resolved','discarded','closed_silent')",
                    (project, recipient, consumer_id, dedup_key),
                ).fetchone()
            terminal = None
            if episode_scoped and existing is None:
                terminal = self._connection.execute(
                    "SELECT id, state FROM incidents WHERE project = ? AND recipient = ? "
                    "AND IFNULL(consumer_id, '') = IFNULL(?, '') AND dedup_key = ? "
                    "AND correlation_id = ? AND state = 'resolved' "
                    "ORDER BY resolved_at DESC, rowid DESC LIMIT 1",
                    (project, recipient, consumer_id, dedup_key, correlation_id),
                ).fetchone()
            deduplicated = existing is not None
            event = self._apply_source_severity(event, project, recipient)
            if existing is None and terminal is None:
                incident_id = f"inc_{uuid.uuid4().hex}"
                # Read the revision in the INSERT so the pin and the first plan
                # share a transaction even with an independent policy writer.
                self._connection.execute(
                    "INSERT INTO incidents(id, project, recipient, kind, severity, title, body, operator_note, "
                    "dedup_key, collapse_key, consumer_id, state, occurrences, created_at, updated_at, last_signal_at, event_type, "
                    "producer, plugin, correlation_id, parent_event_id, parent_incident_id, peer_ip, source_ip, "
                    "proxy_ip, forwarded_for, consumer_policy_revision) VALUES ("
                    + ", ".join(["?"] * 11) + ", 'open', 1, " + ", ".join(["?"] * 13)
                    + ", COALESCE((SELECT policy_revision FROM consumers WHERE id = ?), 0))",
                    (incident_id, project, recipient, str(event["kind"]), str(event["severity"]), str(event["title"]),
                     str(event.get("body") or ""), str(event.get("operator_note") or "").strip() or None,
                     dedup_key, event.get("collapse_key"), consumer_id, now, now, now, event_type, producer, plugin,
                     correlation_id, parent_event_id, parent_incident_id, ingress.get("peer_ip"),
                     ingress.get("source_ip"), ingress.get("proxy_ip"), ingress.get("forwarded_for"), consumer_id),
                )
                self._audit(incident_id, "incident_created", "producer", {"dedup_key": dedup_key})
                silent = self._connection.execute(
                    "SELECT id FROM incidents WHERE project = ? AND recipient = ? AND IFNULL(consumer_id, '') = IFNULL(?, '') "
                    "AND dedup_key = ? AND state = 'closed_silent' AND id != ? ORDER BY resolved_at DESC, rowid DESC LIMIT 1",
                    (project, recipient, consumer_id, dedup_key, incident_id)).fetchone()
                if silent is not None:
                    self._audit(incident_id, "incident_returned_after_silence", "producer",
                                {"dedup_key": dedup_key, "previous_incident_id": str(silent["id"])})
                if parent_incident_id:
                    self._audit(incident_id, "incident_child_linked", "producer", {"parent_incident_id": parent_incident_id, "parent_event_id": parent_event_id})
            elif existing is not None:
                incident_id = str(existing["id"])
                self._connection.execute("UPDATE incidents SET occurrences = occurrences + 1, title = ?, body = ?, operator_note = ?, updated_at = ?, last_signal_at = ? WHERE id = ?", (str(event["title"]), str(event.get("body") or ""), str(event.get("operator_note") or "").strip() or None, now, now, incident_id))
                self._audit(incident_id, "incident_repeated", "producer", {"dedup_key": dedup_key})
            else:
                incident_id = str(terminal["id"])
                self._connection.execute("UPDATE incidents SET occurrences = occurrences + 1 WHERE id = ?", (incident_id,))
                self._audit(incident_id, "incident_terminal_repeated", "producer", {
                    "dedup_key": dedup_key, "correlation_id": correlation_id,
                })
            event_id = f"evt_{uuid.uuid4().hex}"
            self._connection.execute("INSERT INTO events(idempotency_key, event_id, incident_id, payload_json, created_at, event_type, producer, plugin, correlation_id, parent_event_id, parent_incident_id, peer_ip, source_ip, proxy_ip, forwarded_for) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)", (idempotency_key, event_id, incident_id, payload_json, now, event_type, producer, plugin, correlation_id, parent_event_id, parent_incident_id, ingress.get("peer_ip"), ingress.get("source_ip"), ingress.get("proxy_ip"), ingress.get("forwarded_for")))
            if terminal is not None:
                ingress.update({"project": project, "profile_id": consumer_id, "severity": str(event["severity"]), "event_type": event_type, "producer": producer, "plugin": plugin, "correlation_id": correlation_id, "parent_incident_id": parent_incident_id, "parent_event_id": parent_event_id})
                self._audit(incident_id, "event_ingress", "producer", ingress)
                terminal_incident = self.get_incident(incident_id) or {}
                return {"event_id": event_id, "incident_id": incident_id, "state": "resolved", "deduplicated": True, "idempotent": False, "initial_delivery_id": None, "agent_job_delivery_id": None, "notifications_muted": bool(terminal_incident.get("notifications_muted"))}
            from .incident_lifecycle import observe_degraded
            observe_degraded(self, token, incident_id, event)
            ingress.update({"project": project, "profile_id": consumer_id, "severity": str(event["severity"]), "event_type": event_type, "producer": producer, "plugin": plugin, "correlation_id": correlation_id, "parent_incident_id": parent_incident_id, "parent_event_id": parent_event_id})
            self._audit(incident_id, "event_ingress", "producer", ingress)
            notifications_muted = self._notification_scope_muted(project, recipient, dedup_key)
            if not notifications_muted:
                from .web_push import schedule
                schedule(self, incident_id, now)
            self._bind_telegram_family(incident_id, event, now)
            rule_autostart = self._notification_rule_auto_ai_enabled(incident_id, event)
            review_required = (rule_autostart and scope.get('automatic_health_diagnosis', True) is not False
                and agent_job == HEALTH_DIAGNOSIS_AGENT_JOB and event.get('kind') == 'incident'
                and event_type == 'health.degraded' and event.get('severity') in {'notice', 'important'}
                and all(str(event.get(field) or '').strip() for field in ('source_id', 'host_id', 'signal_type', 'correlation_id')))
            if review_required and not self.health_notification_decision(incident_id):
                self._audit(incident_id, "health_notification_waiting_ai", "policy", {})
            from .incident_card import setting
            review_quiet = (rule_autostart and not setting(self, 'telegram_all_notifications_enabled') and self.health_notification_review_required(incident_id)
                            and not (self.health_notification_decision(incident_id) or {}).get("notify_user"))
            notifications_muted = self.get_incident(incident_id)['notifications_muted']
            # Owner policy 2026-11-06 23:55: detection facts stay internal.
            # A scope marked suppress_owner_delivery keeps the incident and the
            # executor launch but never schedules an owner-facing card.
            owner_quiet = bool(scope.get('suppress_owner_delivery')) and event.get('severity') != 'emergency'
            if _onboarding_consumer_id:
                from .consumer_onboarding import schedule_test

                delivery_id = schedule_test(self, incident_id, consumer_id, now)
            else:
                delivery_id = None if notifications_muted or review_quiet or owner_quiet else self._schedule_consumer_policy(incident_id, consumer_id, now)
            if (existing is not None and not notifications_muted and not review_quiet and not owner_quiet
                    and self.original_telegram_card(incident_id, include_private=True) is not None):
                self.queue_incident_card_refresh(incident_id, now)
            if notifications_muted:
                self._audit(incident_id, "notification_suppressed", "policy", {"reason": "operator_mute", "dedup_key": dedup_key})
            elif owner_quiet:
                self._audit(incident_id, "notification_suppressed", "policy", {"reason": "internal_detection_scope", "dedup_key": dedup_key})
            agent_step = "incident" if agent_job == HEALTH_DIAGNOSIS_AGENT_JOB else f"event:{event_id}"
            if agent_job and not rule_autostart:
                self._audit(incident_id, "automatic_ai_suppressed", "policy", {"reason": "operator_rule"})
            agent_delivery_id = self._schedule_delivery(incident_id, f"gptadmin.agent:{agent_job}", agent_step, now, self._health_agent_delivery_target()) if agent_job and rule_autostart else None
            return {"event_id": event_id, "incident_id": incident_id, "state": self.get_incident(incident_id)["state"], "deduplicated": deduplicated, "idempotent": False, "initial_delivery_id": delivery_id, "agent_job_delivery_id": agent_delivery_id, "notifications_muted": notifications_muted}

    def _bind_telegram_family(self, incident_id: str, event: Mapping[str, Any], now: float) -> None:
        """Latch a card owner on the incident itself; records and jobs stay separate."""
        from .incident_card import setting
        incident = self.get_incident(incident_id)
        if incident.get('telegram_card_owner_id'):
            return
        owner, family = incident_id, None
        has_original = self.original_telegram_card(incident_id) is not None
        if (setting(self, 'telegram_group_similar_enabled') and event.get('kind') == 'incident'
                and all(str(event.get(key) or '').strip() for key in ('event_type', 'signal_type', 'source_id', 'host_id'))):
            # Producer issue family is explicit. Absent one, the producer's
            # dedup_key is the reason key and is shared by every node that
            # reports the same cause, so the family stays one card. source_id
            # is unique per node and must not be the fallback: it split one
            # fleet-wide cause into a card per node.
            issue = event.get('issue_family') or event.get('collapse_key') or str(event.get('dedup_key') or '').strip() or event.get('source_id')
            host, source, signal = str(event['host_id']), str(event['source_id']), str(event['signal_type'])
            if not event.get('issue_family') and not event.get('collapse_key') and source in {'host:'+host, 'fleet:'+host} and signal in {'load','cpu','ram','disk'}:
                issue = 'host-signal:' + signal
            identity = [incident['project'], incident['recipient'], incident.get('consumer_id'), event['event_type'], event['signal_type'], issue]
            family = 'telegram-family:' + hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()
            if not has_original:
                cutoff = now - setting(self, 'telegram_group_window_seconds')
                candidates = self._connection.execute(
                    "SELECT card.id,card.state,COALESCE(card.resolved_at,card.created_at) AS resolved_at "
                    "FROM incidents AS member JOIN incidents AS card "
                    "ON card.id=COALESCE(member.telegram_card_owner_id,member.id) "
                    "WHERE member.project=? AND member.recipient=? AND member.collapse_key=? "
                    "AND member.id!=? AND member.state NOT IN ('discarded','closed_silent') "
                    "AND card.state!='closed_silent' "
                    "AND (member.state!='resolved' OR member.created_at>=?) "
                    "GROUP BY card.id ORDER BY MIN(member.created_at),MIN(member.rowid)",
                    (incident['project'], incident['recipient'], family, incident_id, cutoff),
                )
                for candidate in candidates:
                    # An open member can still point to a long-resolved owner.
                    # Its unknown send stays fenced in that older card group.
                    if (candidate['state'] == 'resolved' and candidate['resolved_at'] < cutoff
                            and self.original_telegram_card(str(candidate['id'])) is None):
                        continue
                    owner = str(candidate['id'])
                    break
        self._connection.execute("UPDATE incidents SET telegram_card_owner_id=?,collapse_key=COALESCE(?,collapse_key) WHERE id=?",
                                 (owner, family, incident_id))

    def telegram_card_owner(self, incident_id: str) -> str:
        incident = self.get_incident(incident_id) or {}
        return str(incident.get('telegram_card_owner_id') or incident_id)

    def incident_card_payload(self, incident_id: str) -> dict[str, Any]:
        return self.delivery_payload({'incident_id': incident_id, 'channel': 'telegram.main', 'target_json': '{}',
                                      'id': '', 'delivery_key': ''})

    def incident_human_question(self, incident_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute("SELECT * FROM human_requests WHERE incident_id=? AND kind='user' "
                                           "ORDER BY created_at DESC,rowid DESC LIMIT 1", (incident_id,)).fetchone()
            return self._human_request_result(self._expire_human_request(row)) if row else None

    def incident_human_choices(self, incident_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute("SELECT * FROM human_requests WHERE incident_id=? AND kind='user' AND mode='choice' "
                                           "ORDER BY created_at DESC,rowid DESC LIMIT 1", (incident_id,)).fetchone()
            return self._human_request_result(self._expire_human_request(row)) if row else None

    def queue_incident_card_refresh(self, incident_id: str, now: float | None = None, step: str | None = None) -> str | None:
        """Latest state is read at delivery; the existing queue survives restarts."""
        with self._lock, self._connection:
            from .incident_card import setting
            now = time.time() if now is None else now
            if (self.health_notification_review_required(incident_id)
                    and self.original_telegram_card(incident_id) is None
                    and not (self.health_notification_decision(incident_id) or {}).get('notify_user')):
                question = self.incident_human_question(incident_id)
                if not question or question.get('state') != 'pending':
                    # Progress updates the durable incident without a first
                    # card. A real pending operator question must stay visible.
                    return None
            owner = self.get_incident(self.telegram_card_owner(incident_id)) or {}
            due = max(now, float(owner.get('telegram_card_updated_at') or 0) + setting(self, 'telegram_card_edit_interval_seconds'))
            incident = self.get_incident(incident_id) or {}
            resolved = incident.get('state') == 'resolved'
            status = 'resolved' if resolved else 'progress'
            card = self.original_telegram_card(incident_id)
            if resolved:
                # A closed card can be updated/deleted, never created again.
                if card is None:
                    return None
                # A late refresh must not replay an unconfirmed deletion/edit
                # of this shared card under a fresh delivery key.
                pending = self._connection.execute(
                    "SELECT 1 FROM deliveries WHERE incident_id IN "
                    "(SELECT id FROM incidents WHERE id=? OR telegram_card_owner_id=?) "
                    "AND channel='telegram.main' AND status IN ('claimed','sending','uncertain',?) "
                    "AND CAST(json_extract(target_json,'$.incident_card.chat_id') AS TEXT)=? "
                    "AND CAST(json_extract(target_json,'$.incident_card.message_id') AS TEXT)=? LIMIT 1",
                    (owner.get('id', incident_id), owner.get('id', incident_id), RECONCILIATION_PENDING,
                     str(card['chat_id']), str(card['message_id'])),
                ).fetchone()
                if pending:
                    return None
                phase = self._connection.execute(
                    'SELECT payload_json FROM resolution_events WHERE incident_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1',
                    (incident_id,),
                ).fetchone()
                if phase and json.loads(phase['payload_json']).get('event_type') == 'health.phase_changed':
                    status = 'phase_changed'
            else:
                card = card or self.manual_ai_card(incident_id)
            refresh_target = {'health_outcome': {'status': status}, 'card_refresh': True}
            if card:
                refresh_target['incident_card'] = card
            if step:
                return self._schedule_delivery(incident_id, 'telegram.main', step, due, refresh_target)
            # Only an unadmitted refresh may be reused. Never reset sending/unknown.
            row = self._connection.execute("SELECT id FROM deliveries WHERE incident_id=? AND channel='telegram.main' "
                                           "AND json_extract(target_json,'$.card_refresh')=1 AND status='queued' ORDER BY created_at DESC LIMIT 1", (incident_id,)).fetchone()
            if row:
                return str(row['id'])
            return self._schedule_delivery(incident_id, 'telegram.main', 'card-refresh:' + uuid.uuid4().hex, due,
                                           refresh_target)

    def _existing_create_event_reply(self, previous, payload_json, scope, _onboarding_consumer_id):
        """Read-only projection of an existing legacy event inside its admission snapshot."""
        matches = (previous['payload_sha256'] == hashlib.sha256(payload_json.encode()).hexdigest()
                   if previous['payload_sha256'] else previous['payload_json'] == payload_json)
        if not matches:
            raise IdempotencyConflict("Idempotency-Key was already used with different event content")
        previous_incident = self.get_incident(str(previous["incident_id"]))
        if _onboarding_consumer_id and previous_incident["consumer_id"] != _onboarding_consumer_id:
            raise IdempotencyConflict("Idempotency-Key belongs to a different consumer")
        initial = self._connection.execute(
            "SELECT id FROM deliveries WHERE incident_id = ? AND channel NOT LIKE 'gptadmin.agent:%' ORDER BY created_at, id LIMIT 1",
            (previous["incident_id"],),
        ).fetchone()
        previous_event = json.loads(previous["payload_json"])
        previous_job = self._effective_agent_job(previous_event, scope) if isinstance(previous_event, dict) else ""
        agent_delivery = self._connection.execute(
            "SELECT id FROM deliveries WHERE delivery_key = ?",
            (f"{previous['incident_id']}:gptadmin.agent:{previous_job}:event:{previous['event_id']}",),
        ).fetchone() if previous_job else None
        if previous_job == HEALTH_DIAGNOSIS_AGENT_JOB:
            agent_delivery = self._connection.execute(
                "SELECT id FROM deliveries WHERE delivery_key = ?",
                (f"{previous['incident_id']}:gptadmin.agent:{previous_job}:incident",),
            ).fetchone() or agent_delivery
        previous_incident = self.get_incident(previous["incident_id"])
        return {"event_id": previous["event_id"], "incident_id": previous["incident_id"], "state": previous_incident["state"], "deduplicated": False, "idempotent": True, "initial_delivery_id": initial["id"] if initial else None, "agent_job_delivery_id": agent_delivery["id"] if agent_delivery else None, "notifications_muted": bool(previous_incident.get("notifications_muted"))}

    def _builtin_profile_for_event(self, event: Mapping[str, Any]) -> str:
        """Resolve a legacy event to the ordinary built-in mode profile."""
        severity = str(event.get("severity") or "")
        profile_key = severity if severity in {"emergency", "important"} else "log"
        return f"profile_{profile_key}"

    def _initial_channel_for_profile(self, profile_id: str | None) -> str:
        if not profile_id:
            return "telegram.main"
        row = self._connection.execute("SELECT profile_type FROM consumers WHERE id = ?", (profile_id,)).fetchone()
        return "telegram.main" if row is None or str(row["profile_type"]) == "builtin" else f"telegram.consumer:{profile_id}"

    def resolve_event(self, token: str, idempotency_key: str, event: Mapping[str, Any]) -> dict[str, Any]:
        """Resolve an active incident by stable producer identity, idempotently."""
        if not idempotency_key.strip():
            raise ValidationError("Idempotency-Key is required")
        self._validate_resolution(event)
        project, recipient, dedup_key = (str(event["project"]), str(event["recipient"]), str(event["dedup_key"]))
        # The store's own watchers (phone line) resolve what they opened.
        resolution_scope = {"project": project, "max_severity": "emergency"} if token == self._STORE_TOKEN else self._scope(token, project)
        if resolution_scope.get('incident_role') == 'executor':
            raise AuthorizationError('executor credentials cannot resolve incidents')
        payload_json = json.dumps(dict(event), ensure_ascii=False, sort_keys=True)
        now = time.time()
        with self._lock, self._connection:
            previous = self._connection.execute(
                "SELECT event_id, incident_id, payload_json FROM resolution_events WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if previous is not None:
                if previous["payload_json"] != payload_json:
                    raise IdempotencyConflict("Idempotency-Key was already used with different event content")
                incident = self.get_incident(str(previous["incident_id"])) if previous["incident_id"] else None
                return {
                    "event_id": previous["event_id"],
                    "incident_id": previous["incident_id"],
                    "resolved": bool(previous["incident_id"] is not None),
                    "state": incident["state"] if incident else "not_found",
                    "idempotent": True,
                }
            correlation_id = str(event.get("correlation_id") or "")[:256] or None
            event_type = str(event.get("event_type") or "")[:128]
            if event_type.startswith("health.") and correlation_id is not None:
                scoped_consumer = str(resolution_scope.get("consumer_id") or "")
                if scoped_consumer:
                    row = self._connection.execute(
                        "SELECT id, severity FROM incidents WHERE project = ? AND recipient = ? AND dedup_key = ? "
                        "AND IFNULL(consumer_id, '') = ? AND correlation_id = ? AND state NOT IN ('resolved','discarded','closed_silent')",
                        (project, recipient, dedup_key, scoped_consumer, correlation_id),
                    ).fetchone()
                else:
                    row = self._connection.execute(
                        "SELECT id, severity FROM incidents WHERE project = ? AND recipient = ? AND dedup_key = ? "
                        "AND correlation_id = ? AND state NOT IN ('resolved','discarded','closed_silent')",
                        (project, recipient, dedup_key, correlation_id),
                    ).fetchone()
                if row is None:
                    if scoped_consumer:
                        conflicting = self._connection.execute(
                            "SELECT id FROM incidents WHERE project = ? AND recipient = ? AND dedup_key = ? "
                            "AND IFNULL(consumer_id, '') = ? AND state NOT IN ('resolved','discarded','closed_silent') LIMIT 1",
                            (project, recipient, dedup_key, scoped_consumer),
                        ).fetchone()
                    else:
                        conflicting = self._connection.execute(
                            "SELECT id FROM incidents WHERE project = ? AND recipient = ? AND dedup_key = ? "
                            "AND state NOT IN ('resolved','discarded','closed_silent') LIMIT 1",
                            (project, recipient, dedup_key),
                        ).fetchone()
                    if conflicting is not None:
                        raise ValidationError("health recovery correlation_id does not match an active episode")
            else:
                row = self._connection.execute(
                    "SELECT id, severity FROM incidents WHERE project = ? AND recipient = ? AND dedup_key = ? AND state NOT IN ('resolved','discarded','closed_silent')",
                    (project, recipient, dedup_key),
                ).fetchone()
            event_id = f"evt_{uuid.uuid4().hex}"
            incident_id = str(row["id"]) if row is not None else None
            if incident_id is not None:
                self._require_severity(resolution_scope, str(row["severity"]))
                if event_type == 'health.phase_changed' and (event.get('next_severity') not in {'important', 'critical'} or event.get('next_severity') == row['severity']):
                    raise ValidationError('health severity phase must change to a different valid level')
                source_matches = self._source_health_recovery_matches(incident_id, event)
                lifecycle = self.incident_lifecycle(incident_id)
                if lifecycle and event_type in {'health.recovered', 'health.phase_changed'}:
                    from .incident_lifecycle import principal
                    source_row = self._connection.execute('SELECT * FROM incident_lifecycle WHERE incident_id=?',(incident_id,)).fetchone()
                    from .incident_lifecycle import bind_source
                    bind_source(self, token, source_row, allow_legacy_consumer_verifier=True)
                    if principal(self,token) == source_row['executor_principal']:
                        raise AuthorizationError('recovery requires the original source principal')
                    if not source_matches:
                        raise ValidationError('recovery is stale or needs a current source check')
                if lifecycle and event_type == 'health.recovered':
                    # A shared target is observed by several nodes: one green of
                    # one observer is not a recovery of the target.  The source
                    # may not close such an episode on its own first sample.
                    group = lifecycle.get('group') if isinstance(lifecycle, Mapping) else {}
                    shared = bool(str((group or {}).get('service') or '').strip())
                    if shared:
                        from .incident_lifecycle import sustained_healthy
                        if not sustained_healthy(self, incident_id):
                            raise ValidationError(
                                'health recovery of a shared target requires a sustained confirmation')
                if event_type == 'health.phase_changed' and not source_matches:
                    raise ValidationError('health severity phase requires the matching typed source')
                if not source_matches:
                    self._require_health_resolution_gate(incident_id)
                self._transition(incident_id, "resolved", "producer")
                if event_type.startswith("health."):
                    self.schedule_health_outcome(incident_id, 'phase_changed' if event_type == 'health.phase_changed' else 'recovered', 'producer-phase' if event_type == 'health.phase_changed' else 'producer-recovery')
            self._connection.execute(
                "INSERT INTO resolution_events(idempotency_key, event_id, project, recipient, dedup_key, payload_json, incident_id, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (idempotency_key, event_id, project, recipient, dedup_key, payload_json, incident_id, now),
            )
            return {
                "event_id": event_id,
                "incident_id": incident_id,
                "resolved": incident_id is not None,
                "state": "resolved" if incident_id is not None else "not_found",
                "idempotent": False,
            }

    def _health_agent_delivery_target(self) -> dict[str, Any]:
        """Snapshot intent to resolve the project route at admission time."""
        from .incident_model_policy import PROJECT_ROUTE_INTENT
        return {"incident_model": PROJECT_ROUTE_INTENT}

    def _delivery_incident_model(self, target: Mapping[str, Any]) -> str:
        """Return the exact incident route stored in a delivery target.

        The write path and this read path accept the same routes: every
        OmniRoute route the operator may type by hand. A route that is not
        usable fails closed here instead of silently launching another model.
        """
        from .incident_model_policy import incident_model_error, is_incident_model
        blocked = str(target.get("incident_model_error") or "").strip()
        if blocked:
            raise IncidentModelConfigurationError(f"Модель анализа инцидентов не настроена: {blocked}")
        route = str(target.get("incident_model") or "").strip()
        if not route:
            return ""
        if not is_incident_model(route):
            raise IncidentModelConfigurationError(
                "Маршрут модели анализа инцидентов в доставке недопустим: "
                f"{incident_model_error(route)}"
            )
        return route

    def _merge_delivery_target(self, delivery_id: str, values: Mapping[str, Any]) -> None:
        """Merge values into one delivery target without dropping its snapshot."""
        row = self._connection.execute("SELECT target_json FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
        try:
            target = json.loads(row["target_json"]) if row is not None and row["target_json"] else {}
        except (TypeError, json.JSONDecodeError):
            target = {}
        if not isinstance(target, dict):
            target = {}
        target.update({str(key): value for key, value in values.items()})
        self._connection.execute(
            "UPDATE deliveries SET target_json=? WHERE id=?",
            (json.dumps(target, ensure_ascii=False), delivery_id),
        )

    def consumer_policy_is_matrix_only(self, consumer_id: str, *, revision: int | None = None) -> bool:
        """True when the effective policy of a consumer is explicit and Matrix only.

        An explicit policy whose every enabled stage names Matrix is the
        operator decision that this recipient is contacted over Matrix and over
        nothing else. The builtin ladder, the incident call chain and every
        failure neighbour must respect that decision.
        """
        rows = self._connection.execute(
            "SELECT platform, kind FROM versioned_consumer_policy_stages WHERE consumer_id = ? AND enabled = 1 "
            "AND revision = COALESCE(?, (SELECT policy_revision FROM consumers WHERE id = ?))",
            (consumer_id, revision, consumer_id),
        ).fetchall()
        explicit = False
        for row in rows:
            platform = str(row["platform"] or "").strip().lower()
            if not platform:
                kind = str(row["kind"] or "").strip().lower()
                platform = kind.split(".", 1)[0]
            if not platform:
                # An unknown legacy route keeps the product defaults.
                return False
            explicit = True
            if platform != MATRIX_ONLY_POLICY_PLATFORM:
                return False
        return explicit

    def incident_matrix_destination(self, incident_id: str) -> dict[str, Any] | None:
        """Return the typed Matrix destination of the incident consumer policy.

        The destination comes from the validated server policy of the consumer,
        never from a producer body. A consumer without an explicit Matrix route
        has no destination and keeps the legacy fixed environment contract.
        """
        scope = self.incident_matrix_scope(incident_id)
        if scope is None:
            return None
        return {
            "account_ref": scope["account_ref"],
            "room_id": scope["room_id"],
            "target": scope["target"],
            "participants": list(scope["participants"]),
        }

    def incident_is_matrix_only(self, incident_id: str) -> bool:
        """True when the incident belongs to a consumer with a Matrix only policy."""
        row = self._connection.execute(
            "SELECT consumer_id, consumer_policy_revision FROM incidents WHERE id = ?", (incident_id,)
        ).fetchone()
        if row is None or not row["consumer_id"]:
            return False
        return self.consumer_policy_is_matrix_only(str(row["consumer_id"]), revision=row["consumer_policy_revision"])

    def channel_denied_by_matrix_only_policy(self, incident_id: str, channel: str) -> bool:
        """Deny every non Matrix transport for an incident of a Matrix only consumer.

        A call is denied for every transport, so a rejected Matrix step can
        never become a phone rung even when a caller asks for one by name.
        """
        name = str(channel or "")
        platform = name.split(".", 1)[0]
        if platform == MATRIX_ONLY_POLICY_PLATFORM:
            return False
        if platform not in NON_MATRIX_TRANSPORT_PLATFORMS and not name.endswith(".call"):
            return False
        return self.incident_is_matrix_only(incident_id)

    def consumer_matrix_scope(self, consumer_id: str, *, revision: int | None = None) -> dict[str, Any] | None:
        """Return the explicit Matrix route of a consumer, if it declares one.

        An explicit Matrix stage that names a room is the operator route of
        this recipient: every Matrix delivery of that consumer stays in that
        room, and only the identities that route declares may answer there.
        """
        row = self._connection.execute(
            "SELECT target_json FROM versioned_consumer_policy_stages "
            "WHERE consumer_id = ? AND enabled = 1 AND platform = ? "
            "AND revision = COALESCE(?, (SELECT policy_revision FROM consumers WHERE id = ?)) "
            "AND previous_step_id IS NULL ORDER BY stage LIMIT 1",
            (consumer_id, MATRIX_ONLY_POLICY_PLATFORM, revision, consumer_id),
        ).fetchone()
        if row is None:
            return None
        try:
            target = json.loads(row["target_json"] or "{}")
        except (TypeError, ValueError):
            return None
        if not isinstance(target, dict):
            return None
        room_id = str(target.get("room_id") or "").strip()
        if not room_id:
            return None
        participants: list[str] = []
        for item in target.get("participants") or []:
            value = str(item).strip()
            if value and value not in participants:
                participants.append(value)
        senders: list[str] = []
        for item in target.get("senders") or []:
            value = str(item).strip()
            if value and value not in senders:
                senders.append(value)
        return {
            "room_id": room_id,
            "participants": participants,
            "senders": senders,
            "target": str(target.get("target") or "").strip(),
            "account_ref": str(target.get("account_ref") or "").strip(),
        }

    def incident_matrix_scope(self, incident_id: str) -> dict[str, Any] | None:
        """Return the explicit Matrix route pinned to the incident."""
        row = self._connection.execute(
            "SELECT consumer_id, consumer_policy_revision FROM incidents WHERE id = ?", (incident_id,)
        ).fetchone()
        if row is None or not row["consumer_id"]:
            return None
        return self.consumer_matrix_scope(str(row["consumer_id"]), revision=row["consumer_policy_revision"])

    def matrix_route_scope_denied(self, incident_id: str, channel: str, target: Mapping[str, Any] | None) -> bool:
        """Deny a Matrix delivery that would leave the explicit route of its consumer.

        The room of the delivery must be the declared room, and a declared
        callee must be one of the declared participants. An unscoped delivery,
        the one the incident call chain would create, is denied as well, so the
        call, the retry and the advance chain cannot leave the route.
        """
        if not str(channel or "").startswith("matrix."):
            return False
        scope = self.incident_matrix_scope(incident_id)
        if scope is None:
            return False
        payload = target if isinstance(target, Mapping) else {}
        if str(payload.get("room_id") or "").strip() != scope["room_id"]:
            return True
        callee = str(payload.get("target") or "").strip()
        if scope["participants"] and callee and callee not in scope["participants"]:
            return True
        return False

    def _pending_operator_question(self, incident_id: str) -> bool:
        """Only a persisted, unanswered question permits a routine interruption."""
        return self._connection.execute(
            "SELECT 1 FROM human_requests WHERE incident_id=? AND kind='user' "
            "AND mode IN ('question','choice') AND state='pending' "
            "AND (expires_at IS NULL OR expires_at>?) LIMIT 1",
            (incident_id, time.time()),
        ).fetchone() is not None

    def _manual_card_update_allowed(self, incident_id: str, channel: str, target: Mapping[str, Any] | None) -> bool:
        """Admit only an explicit manual update of a server-recorded card."""
        if (channel not in {'telegram.main', 'telegram.edit'} or not isinstance(target, Mapping)
                or not self.manual_ai_requested(incident_id)):
            return False
        card = self.original_telegram_card(incident_id) or self.manual_ai_card(incident_id)
        if not card:
            return False
        if channel == 'telegram.edit':
            supplied = target
        else:
            if not any(isinstance(target.get(key), Mapping) for key in ('health_session', 'health_outcome')):
                return False
            # The sender only uses ai_card for a session update. An outcome
            # without incident_card could otherwise fall through to a new send.
            supplied = target.get('incident_card')
            if supplied is None and isinstance(target.get('health_session'), Mapping) and target['health_session']:
                supplied = target.get('ai_card')
        return (isinstance(supplied, Mapping)
                and all(str(supplied.get(key)) == str(card.get(key)) for key in ('chat_id', 'message_id')))

    def _resolved_card_update_allowed(self, incident_id: str, channel: str, target: Mapping[str, Any] | None) -> bool:
        """A recovery/cleanup update can only address the confirmed original."""
        if channel != 'telegram.main' or not isinstance(target, Mapping):
            return False
        outcome = target.get('health_outcome')
        if not isinstance(outcome, Mapping) or outcome.get('status') not in {'resolved', 'recovered', 'phase_changed'}:
            return False
        card = self.original_telegram_card(incident_id)
        supplied = target.get('incident_card')
        return (bool(card) and isinstance(supplied, Mapping)
                and all(str(supplied.get(key)) == str(card.get(key)) for key in ('chat_id', 'message_id')))

    def _is_single_message_incident(self, incident_id: str) -> bool:
        """A critical incident is one message, not a reminder, unless it asks a question."""
        incident = self._connection.execute(
            'SELECT kind,severity FROM incidents WHERE id=?', (incident_id,)).fetchone()
        return (incident is not None and incident['kind'] == 'incident' and incident['severity'] == 'critical'
                and not self._pending_operator_question(incident_id))

    def _opens_group_card(self, incident_id: str, target: Mapping[str, Any] | None) -> bool:
        """Tell whether a refresh opens the one group card of an alert left in a private chat."""
        return (bool((target or {}).get('card_refresh')) and not (target or {}).get('incident_card')
                and self.original_telegram_card(incident_id) is None
                and self.original_telegram_card(incident_id, include_private=True) is not None)

    def _quiet_delivery_reason(self, incident_id: str, channel: str, target: Mapping[str, Any] | None) -> str | None:
        if channel == 'web.push':
            return None
        # Apply the same contract to every transport and to pre-upgrade queues.
        # Agent work is internal; ordinary business notifications keep their policy.
        if channel.startswith('gptadmin.agent:'):
            return None
        incident = self._connection.execute(
            'SELECT kind,severity,event_type FROM incidents WHERE id=?', (incident_id,),
        ).fetchone()
        if incident is not None and incident['event_type'] == 'noticeplace.phone_line_down' and channel.endswith('.call'):
            return 'quiet_incident_work'  # whatever severity the operator gave it: that very line is down
        if incident is None or incident['severity'] == 'emergency':
            return None
        if self._pending_operator_question(incident_id):
            return None
        if channel == 'telegram.main' and ((target or {}).get('health_outcome') or {}).get('options'):
            return None
        internal_notice = str(incident['event_type'] or '') in {'executor.digest', 'agent.done'}
        if incident['kind'] != 'incident' and not internal_notice:
            return None
        if self._manual_card_update_allowed(incident_id, channel, target):
            return None
        if self._resolved_card_update_allowed(incident_id, channel, target):
            return None
        if (incident['kind'] == 'incident' and incident['severity'] == 'critical'
                and (channel in {'telegram.main', 'telegram.message'}
                     or channel.startswith('telegram.consumer:'))
                and (not any((target or {}).get(key) for key in
                             ('health_session', 'health_outcome', 'incident_card'))
                     or self._opens_group_card(incident_id, target))
                # A policy saved before that order may still name a private chat.
                and not self._is_operator_private_chat((target or {}).get('chat_id'))):
            # Owner order 2026-12-22: a critical incident is posted to the
            # Telegram group once. Its later progress, calls and every other
            # channel stay quiet.
            return None
        if (incident['event_type'] == 'noticeplace.phone_line_down' and channel == 'telegram.main'
                and not any((target or {}).get(key) for key in ('health_session', 'health_outcome'))):
            # Owner item 2026-12-29: a dead phone line is a Telegram warning,
            # never a call; its severity stays below the call threshold.
            return None
        return 'quiet_incident_work'

    def _delivery_denial_reason(self, incident_id: str, channel: str, target: Mapping[str, Any] | None) -> str | None:
        """Return why one delivery may not be scheduled, or None when it may."""
        if isinstance(target, Mapping) and target.get('repair_question_clear') is True:
            return None
        quiet_reason = self._quiet_delivery_reason(incident_id, channel, target)
        if quiet_reason:
            return quiet_reason
        if self.channel_denied_by_matrix_only_policy(incident_id, channel):
            return "matrix_only_policy"
        if self.matrix_route_scope_denied(incident_id, channel, target):
            return "matrix_route_scope"
        if channel == "telegram.main":
            from .http_api import telegram_mode, telegram_mode_for_payload, telegram_active_modes_from_environment
            incident = self._row(self._connection.execute(
                "SELECT severity, event_type FROM incidents WHERE id = ?", (incident_id,)
            ).fetchone())
            from .weekly_digest import is_digest
            if incident and is_digest(incident_id, incident['event_type'], target):
                mode = 'notify'
            elif self._pending_operator_question(incident_id) or ((target or {}).get('health_outcome') or {}).get('options'):
                mode = 'decisions'
            elif incident and (self._manual_card_update_allowed(incident_id, channel, target)
                               or self._resolved_card_update_allowed(incident_id, channel, target)):
                mode = telegram_mode_for_payload({'incident': dict(incident), 'target': target,
                    'health_session': (target or {}).get('health_session'),
                    'health_outcome': (target or {}).get('health_outcome')})
            else:
                mode = telegram_mode(dict(incident)) if incident else None
            if incident is not None and mode not in telegram_active_modes_from_environment():
                # The «Логи» chat ships disabled by owner order (23:10): routine
                # noise is never queued, only decisions and notifications are.
                return "inactive_telegram_mode"
        return None

    def delivery_attempt_ceiling(self, delivery: Mapping[str, Any]) -> int | None:
        """Return the attempt ceiling of the policy step of one delivery.

        A generic consumer step states how many times it may be attempted. A
        delivery of such a step never exceeds that number, so a failing
        dependency ends the step instead of looping forever. A delivery
        without a policy step keeps its own lifecycle.
        """
        def field(name: str) -> Any:
            try:
                value = delivery[name]
            except (KeyError, IndexError, TypeError):
                return None
            return value
        policy_step_id = str(field("policy_step_id") or "")
        incident_id = str(field("incident_id") or "")
        if not policy_step_id or not incident_id:
            return None
        row = self._connection.execute(
            "SELECT s.max_repeats FROM versioned_consumer_policy_stages s "
            "JOIN incidents i ON i.consumer_id = s.consumer_id AND i.consumer_policy_revision = s.revision "
            "WHERE s.step_id = ? AND s.enabled = 1 AND i.id = ?",
            (policy_step_id, incident_id),
        ).fetchone()
        if row is None:
            return None
        try:
            repeats = int(row["max_repeats"])
        except (TypeError, ValueError):
            return None
        return repeats if repeats >= 1 else None

    def _schedule_delivery(self, incident_id: str, channel: str, step: str, due_epoch: float, target: Mapping[str, Any] | None = None, policy_step_id: str | None = None, repeat_number: int | None = None) -> str | None:
        """Create a stable scheduled delivery and return its identity."""
        state = self._connection.execute('SELECT state FROM incidents WHERE id=?', (incident_id,)).fetchone()
        if state and state['state'] == 'discarded':
            return None
        denial = self._delivery_denial_reason(incident_id, channel, target)
        if denial is not None:
            self._audit(incident_id, "delivery_denied", "policy", {
                "channel": channel, "step": step, "reason": denial})
            return None
        delivery_key = f"{incident_id}:{channel}:{step}"
        row = self._connection.execute("SELECT id FROM deliveries WHERE delivery_key = ?", (delivery_key,)).fetchone()
        if row is not None:
            return str(row["id"])
        delivery_id = f"dlv_{uuid.uuid4().hex}"
        now = time.time()
        self._connection.execute("INSERT INTO deliveries(id, incident_id, channel, delivery_key, due_at, status, attempt, target_json, policy_step_id, repeat_number, created_at, updated_at) VALUES (?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?, ?)", (delivery_id, incident_id, channel, delivery_key, due_epoch, json.dumps(dict(target or {}), sort_keys=True), policy_step_id, repeat_number, now, now))
        self._audit(incident_id, "delivery_scheduled", "policy", {"delivery_id": delivery_id, "channel": channel, "step": step, "due_at": due_epoch})
        return delivery_id

    def _schedule_consumer_policy(self, incident_id: str, consumer_id: str, now: float) -> str | None:
        """Materialize the root notification before any optional diagnosis."""
        profile = self._connection.execute(
            "SELECT i.consumer_policy_revision, c.profile_type FROM incidents i "
            "LEFT JOIN consumers c ON c.id = i.consumer_id WHERE i.id = ? AND i.consumer_id = ?",
            (incident_id, consumer_id),
        ).fetchone()
        if profile is None:
            return None
        if profile["profile_type"] == "builtin":
            return self._schedule_delivery(incident_id, "telegram.main", "initial", now)
        revision = profile["consumer_policy_revision"]
        generic = self._connection.execute(
            "SELECT step_id, platform, action, target_json FROM versioned_consumer_policy_stages "
            "WHERE consumer_id = ? AND revision = ? AND enabled = 1 AND step_id IS NOT NULL AND previous_step_id IS NULL",
            (consumer_id, revision),
        ).fetchone()
        if generic is not None:
            return self._schedule_delivery(
                incident_id, f"{generic['platform']}.{generic['action']}", f"step:{generic['step_id']}:repeat:1", now,
                json.loads(generic["target_json"]), str(generic["step_id"]), 1,
            )
        stages = self._connection.execute(
            "SELECT kind, target_json FROM versioned_consumer_policy_stages "
            "WHERE consumer_id = ? AND revision = ? AND enabled = 1 ORDER BY stage",
            (consumer_id, revision),
        ).fetchall()
        initial_delivery_id: str | None = None
        for stage in stages:
            target = json.loads(stage["target_json"])
            if stage["kind"] == "telegram":
                channel, step, due_at = f"telegram.consumer:{consumer_id}", "initial", now
            elif stage["kind"] == "matrix":
                channel, step, due_at = "matrix.call", "escalation", now + float(target["delay_seconds"])
                target = {}
            elif stage["kind"] == "phone":
                channel, step, due_at = "android.phone.call", "escalation", now + float(target["delay_seconds"])
            else:
                continue
            delivery_id = self._schedule_delivery(incident_id, channel, step, due_at, target)
            # A configured stage may be denied by quiet/route policy. Keep the
            # incident and its denial audit even when every delivery is denied.
            if initial_delivery_id is None:
                initial_delivery_id = delivery_id
        return initial_delivery_id

    def _stale_alarm_seconds(self) -> float:
        """How long an undelivered alarm card may wait before it is cancelled.

        Retrying a days-old Telegram alarm starves fresh cards and trips rate
        limits; the bound is operator-tunable via runtime settings.
        """
        try:
            value = float(self.get_runtime_setting("telegram_stale_alarm_seconds", "86400"))
        except (TypeError, ValueError):
            value = 86400.0
        return value if value > 0 else 86400.0

    def _quiet_hours_resume_at(self, consumer_id: str | None, channel: str, now_epoch: float) -> float | None:
        """Return the next allowed time for a per-consumer call delivery."""
        if not consumer_id or not channel.endswith(".call"):
            return None
        row = self._connection.execute("SELECT quiet_hours_json FROM consumers WHERE id = ?", (consumer_id,)).fetchone()
        if row is None:
            return None
        try:
            rules = json.loads(row["quiet_hours_json"] or "[]")
        except json.JSONDecodeError:
            return None
        for rule in rules if isinstance(rules, list) else []:
            if not isinstance(rule, Mapping) or "call" not in rule.get("suppress", ["call"]):
                continue
            try:
                timezone = ZoneInfo(str(rule.get("timezone") or "Europe/Moscow"))
                start_hour, start_minute = (int(part) for part in str(rule["start"]).split(":"))
                end_hour, end_minute = (int(part) for part in str(rule["end"]).split(":"))
            except (KeyError, TypeError, ValueError):
                continue
            try:
                local_now = datetime.fromtimestamp(now_epoch, timezone)
            except (OverflowError, OSError, ValueError):
                return None
            start = start_hour * 60 + start_minute
            end = end_hour * 60 + end_minute
            minute = local_now.hour * 60 + local_now.minute
            active = (start <= minute < end) if start < end else (minute >= start or minute < end)
            if not active:
                continue
            end_date = local_now.date() + (timedelta(days=1) if start > end and minute >= start else timedelta())
            resume = datetime.combine(end_date, datetime.min.time(), timezone) + timedelta(hours=end_hour, minutes=end_minute)
            return resume.timestamp()
        return None

    def schedule_escalation(self, incident_id: str, channel: str, due_epoch: float) -> str | None:
        """Schedule one named escalation while the incident remains active."""
        with self._lock, self._connection:
            incident = self.get_incident(incident_id)
            if incident is None:
                raise ValidationError("incident not found")
            if incident["state"] not in DELIVERABLE_STATES:
                raise ValidationError(f"cannot escalate an {incident['state']} incident")
            return self._schedule_delivery(incident_id, channel, "escalation", due_epoch)

    def schedule_escalation_if_active(self, incident_id: str, channel: str, due_epoch: float) -> str | None:
        """Schedule an escalation unless an ACK or resolve already closed it."""
        with self._lock, self._connection:
            incident = self.get_incident(incident_id)
            if incident is None or incident["state"] not in DELIVERABLE_STATES:
                return None
            return self._schedule_delivery(incident_id, channel, "escalation", due_epoch)

    def schedule_incident_call_chain_if_active(self, incident_id: str, due_epoch: float, fenced_plan=None) -> str | None:
        """Materialize only Matrix; successors need their predecessor's receipt."""
        from .incident_call_chain import start
        with self._lock, self._connection:
            return start(self, incident_id, due_epoch, fenced_plan)

    def schedule_telegram_repeat_if_active(self, incident_id: str, sequence: int, due_epoch: float) -> str | None:
        """Persist one uniquely keyed critical repeat unless the incident is closed."""
        if sequence < 1:
            raise ValidationError("repeat sequence must be positive")
        with self._lock, self._connection:
            incident = self.get_incident(incident_id)
            if incident is None or incident["state"] not in DELIVERABLE_STATES:
                return None
            if self._is_single_message_incident(incident_id):
                return None
            return self._schedule_delivery(incident_id, "telegram.main", f"repeat:{sequence}", due_epoch)

    def claim_runtime_lease(self, name: str, holder: str, ttl_seconds: float = 45, now: float | None = None) -> bool:
        """Elect one bounded task owner using the same durable transaction store."""
        from .runtime_lease import claim

        moment = time.time() if now is None else float(now)
        with self._lock, self._connection:
            return claim(self._connection, str(name), str(holder), moment, ttl_seconds)

    def run_history_retention_tick(self):
        """Run the due slice of history maintenance on the worker clock."""
        from .maintenance_clock import MaintenanceClock
        with self._lock:
            clock = getattr(self, '_maintenance_clock', None)
            if clock is None:
                clock = self._maintenance_clock = MaintenanceClock()
        return clock.tick(self)

    def claim_due_deliveries(self, now_epoch: float | None = None, limit: int = 20, lease_seconds: float = 60, channel_group: str | None = None, delivery_id: str | None = None) -> list[dict[str, Any]]:
        """Claim due work and reclaim an expired worker lease after a crash.

        The bounded lease intentionally permits a rare duplicate after a worker
        dies mid-send. That is safer than stranding a critical notification.
        """
        now = time.time() if now_epoch is None else now_epoch
        channel_filters = {
            None: "d.channel != 'web.push' AND " + _NOT_PULLED,
            "message": "(d.channel IN ('telegram.main', 'telegram.message', 'telegram.edit') OR d.channel LIKE 'telegram.consumer:%' OR d.channel LIKE '%.message')",
            "call": "d.channel LIKE '%.call'",
            "agent": "d.channel LIKE 'gptadmin.agent:%' AND " + _NOT_PULLED,
        }
        if channel_group not in channel_filters:
            raise ValidationError("unsupported delivery channel group")
        with self._lock, self._connection:
            if channel_group in (None, 'call'):
                from .call_outcomes import resume_pending
                resume_pending(self)
            # Age in the database clock domain: python time may be mocked, the
            # delivery rows are not.
            db_now = float(self._connection.execute("SELECT strftime('%s','now')").fetchone()[0])
            stale_before = db_now - self._stale_alarm_seconds()
            rows = self._connection.execute(
                "SELECT d.*, i.consumer_id FROM deliveries d JOIN incidents i ON i.id = d.incident_id WHERE i.state != 'discarded' AND ((d.status = 'queued' AND d.due_at <= ?) OR (d.status = 'claimed' AND d.claimed_at <= ?)) AND (i.state IN (?, ?) OR (d.channel LIKE 'gptadmin.agent:%' AND i.state='acknowledged') OR " + _SESSION_NOTICE_SQL + ") AND (i.snoozed_until IS NULL OR i.snoozed_until <= ?) AND " + channel_filters[channel_group] + " AND (? IS NULL OR d.id=?) AND (d.channel LIKE 'gptadmin.agent:%' OR json_extract(d.target_json,'$.repair_question_clear') IS 1 OR NOT EXISTS (SELECT 1 FROM notification_mutes m WHERE m.project = i.project AND m.recipient = i.recipient AND m.unmuted_at IS NULL AND (m.match_mode = 'prefix' AND (substr(COALESCE(i.collapse_key,i.dedup_key),1,length(m.dedup_key)) = m.dedup_key OR substr(i.dedup_key,1,length(m.dedup_key)) = m.dedup_key) OR m.match_mode != 'prefix' AND m.dedup_key IN (i.dedup_key,COALESCE(i.collapse_key,i.dedup_key))))) ORDER BY CASE WHEN json_extract(d.target_json,'$.health_outcome.status') IN ('recovered','resolved','phase_changed') THEN -2 WHEN i.severity='emergency' OR d.channel LIKE '%.call' THEN -1 WHEN d.channel IN ('telegram.main', 'telegram.message', 'telegram.edit') OR d.channel LIKE 'telegram.consumer:%' OR d.channel LIKE '%.message' THEN 0 WHEN d.channel LIKE 'gptadmin.agent:%' THEN 1 ELSE 2 END, d.due_at LIMIT ?",
                (now, now - max(1, lease_seconds), *DELIVERABLE_STATES, now, delivery_id, delivery_id, limit),
            ).fetchall()
            result: list[dict[str, Any]] = []
            for row in rows:
                denial = self._delivery_denial_reason(str(row['incident_id']), str(row['channel']), json.loads(row['target_json'] or '{}'))
                if denial:
                    self._connection.execute(
                        "UPDATE deliveries SET status='cancelled',last_error=?,updated_at=? WHERE id=? AND status IN ('queued','claimed')",
                        (denial, now, row['id']))
                    self._audit(str(row['incident_id']), 'delivery_denied', 'policy',
                                {'delivery_id': row['id'], 'reason': denial})
                    continue
                quiet_resume = self._quiet_hours_resume_at(row["consumer_id"], str(row["channel"]), now)
                if quiet_resume is not None and quiet_resume > now:
                    self._connection.execute("UPDATE deliveries SET due_at = ?, updated_at = ? WHERE id = ?", (quiet_resume, now, row["id"]))
                    continue
                if (str(row["channel"]) in {"telegram.main", "telegram.message"} or str(row["channel"]).startswith("telegram.consumer:")) \
                        and float(row["created_at"]) < stale_before:
                    # An alarm card older than the staleness bound carries stale
                    # information; retrying it for days starves fresh cards and
                    # trips Telegram rate limits (2026-11-07 queue stall).
                    self._connection.execute(
                        "UPDATE deliveries SET status = 'cancelled', last_error = 'Карточка устарела и не доставляется (старше суток)', updated_at = ? WHERE id = ?",
                        (now, row["id"]))
                    self._audit(str(row["incident_id"]), "delivery_denied", "policy",
                                {"channel": row["channel"], "delivery_id": row["id"], "reason": "stale_alarm_card"})
                    continue
                cursor = self._connection.execute("UPDATE deliveries SET status = 'claimed', claimed_at = ?, attempt = attempt + 1, updated_at = ? WHERE id = ? AND (status = 'queued' OR (status = 'claimed' AND claimed_at <= ?))", (now, now, row["id"], now - max(1, lease_seconds)))
                if cursor.rowcount != 1:
                    continue
                if row['channel'] in ('gptadmin.agent:health-diagnosis', 'gptadmin.agent:health-remediation'):
                    from .repair_loop import claim_allowed
                    if not claim_allowed(self, row, db_now):
                        self._connection.execute("UPDATE deliveries SET status='queued',attempt=attempt-1,claimed_at=NULL,due_at=? WHERE id=? AND status='claimed'", (now+15,row['id']))
                        continue
                claimed = self._connection.execute("SELECT * FROM deliveries WHERE id = ?", (row["id"],)).fetchone()
                result.append(dict(claimed))
            return result

    def reconciliation_pending_deliveries(self, limit: int = 20, channels: list[str] | None = None, now: float | None = None) -> list[dict[str, Any]]:
        """Return bounded readback work without reopening an external send."""
        now = time.time() if now is None else float(now)
        with self._lock:
            channel_filter = ("(d.channel IN (" + ",".join("?" for _ in channels) + ") OR d.created_at<=?)"
                              if channels else "d.created_at<=?")
            channel_params = (*(channels or []), now - 86400) if channels else (now - 86400,)
            rows = self._connection.execute(
                "SELECT d.*, i.consumer_id FROM deliveries d JOIN incidents i ON i.id=d.incident_id "
                "WHERE " + channel_filter + " AND d.status = ? AND i.state != 'discarded' "
                "AND (d.created_at<=? OR json_extract(d.result_json, '$._reconciliation.next_at') IS NULL "
                "OR json_extract(d.result_json, '$._reconciliation.next_at')<=?) "
                "ORDER BY CASE WHEN d.created_at<=? THEN 0 ELSE 1 END, d.updated_at, d.rowid LIMIT ?",
                (*channel_params, RECONCILIATION_PENDING, now - 86400, now, now - 86400,
                 max(1, min(int(limit), 100))),
            ).fetchall()
            return [dict(row) for row in rows]

    @contextmanager
    def delivery_send_lock(self):
        """Serialize claim reconciliation with the final external delivery reservation."""
        with self._lock:
            yield

    def delivery_is_claimed(self, delivery_id: str, claimed_at: float | None = None, attempt: int | None = None) -> bool:
        """Return whether the worker still owns the exact durable lease generation."""
        with self._lock:
            row = self._connection.execute("SELECT status, claimed_at, attempt FROM deliveries WHERE id = ?", (delivery_id,)).fetchone()
            if row is None or str(row["status"]) != "claimed":
                return False
            if claimed_at is not None and float(row["claimed_at"] or 0) != float(claimed_at):
                return False
            if attempt is not None and int(row["attempt"] or 0) != int(attempt):
                return False
            return True

    def reserve_delivery_send(self, delivery_id: str, claimed_at: float, attempt: int) -> bool:
        """Durably reserve one lease generation before crossing an external send boundary."""
        now = time.time()
        with self._lock, self._connection:
            before = self._connection.execute('SELECT * FROM deliveries WHERE id=?', (delivery_id,)).fetchone()
            if before is None or before['status'] != 'claimed' or before['claimed_at'] != claimed_at or before['attempt'] != attempt:
                return False
            denial = self._delivery_denial_reason(str(before['incident_id']), str(before['channel']), json.loads(before['target_json'] or '{}'))
            if self._connection.execute("SELECT 1 FROM incidents WHERE id=? AND state='closed_silent'",
                                        (before['incident_id'],)).fetchone():
                denial = 'incident_closed_silent'
            if denial:
                self._connection.execute(
                    "UPDATE deliveries SET status='cancelled',last_error=?,updated_at=? WHERE id=? AND status='claimed' AND claimed_at=? AND attempt=?",
                    (denial, now, delivery_id, claimed_at, attempt))
                self._audit(str(before['incident_id']), 'delivery_denied', 'policy', {'delivery_id': delivery_id, 'reason': denial})
                return False
            cursor = self._connection.execute(
                "UPDATE deliveries SET status = 'sending', last_error = NULL, updated_at = ? WHERE id = ? AND status = 'claimed' AND claimed_at = ? AND attempt = ?",
                (now, delivery_id, claimed_at, attempt),
            )
            if cursor.rowcount != 1:
                return False
            row = self._connection.execute(
                "SELECT d.*, i.project, i.recipient, i.dedup_key, i.collapse_key FROM deliveries d JOIN incidents i ON i.id=d.incident_id WHERE d.id=?", (delivery_id,),
            ).fetchone()
            if row is not None and str(row["channel"]).startswith("telegram.") and not str(row["channel"]).endswith(".call") and not row['delivery_key'].endswith(':calls-missed'):
                owner_id = self.telegram_card_owner(str(row['incident_id']))
                owner = self.get_incident(owner_id) or {}
                from .incident_card import setting
                next_edit = float(owner.get('telegram_card_updated_at') or 0) + setting(self, 'telegram_card_edit_interval_seconds')
                target = json.loads(row['target_json'] or '{}')
                recovery = (target.get('health_outcome') or {}).get('status') in {'recovered','resolved','phase_changed'}
                competing_send = self._connection.execute(
                    "SELECT id FROM deliveries WHERE incident_id IN (SELECT id FROM incidents WHERE id=? OR telegram_card_owner_id=?) "
                    "AND (channel LIKE 'telegram.%' AND channel NOT LIKE '%.call') AND id!=? AND status='sending' LIMIT 1",
                    (owner_id, owner_id, delivery_id),
                ).fetchone()
                if competing_send:
                    from .delivery_retry import CARD_RECEIPT_PENDING, dependency_retry_delay
                    self._connection.execute("UPDATE deliveries SET status='queued',due_at=?,claimed_at=NULL,last_error=?,updated_at=? WHERE id=?",
                                             (max(next_edit, now + dependency_retry_delay(attempt)), CARD_RECEIPT_PENDING, now, delivery_id))
                    return False
                if (str(row["channel"]) != "telegram.edit" and self.original_telegram_card(str(row['incident_id'])) is not None
                        and now < next_edit and not recovery):
                    self._connection.execute("UPDATE deliveries SET status='queued',due_at=?,claimed_at=NULL,updated_at=? WHERE id=?",
                                             (next_edit, now, delivery_id))
                    return False
                # All stages share the same external creation boundary. A lost
                # first receipt cannot authorize another message, even when the
                # competing lease was claimed before deployment.
                if self.original_telegram_card(str(row["incident_id"])) is None:
                    obstruction = self._connection.execute(
                        "SELECT id FROM deliveries WHERE incident_id IN (SELECT id FROM incidents WHERE id=? OR telegram_card_owner_id=?) AND (channel LIKE 'telegram.%' AND channel NOT LIKE '%.call') "
                        "AND id!=? AND status IN ('sending','uncertain',?) "
                        # An edit of a known card and a connection that never opened
                        # cannot have created another message.
                        "AND (status='sending' OR (json_extract(COALESCE(target_json,'{}'),'$.incident_card.message_id') IS NULL "
                        "AND COALESCE(last_error,'') NOT LIKE '%<urlopen error timed out>%' "
                        "AND COALESCE(last_error,'') NOT LIKE '%<urlopen error %handshake operation timed out>%')) LIMIT 1",
                        (owner_id, owner_id, delivery_id, RECONCILIATION_PENDING),
                    ).fetchone()
                    if obstruction:
                        from .delivery_retry import CARD_RECEIPT_PENDING, dependency_retry_delay
                        self._connection.execute(
                            "UPDATE deliveries SET status='queued',due_at=?,claimed_at=NULL,last_error=?,updated_at=? WHERE id=?",
                            (now + dependency_retry_delay(attempt), CARD_RECEIPT_PENDING, now, delivery_id),
                        )
                        return False
            if row is not None and str(row["channel"]).endswith(".call"):
                return self._reserve_problem_call(dict(row), now)
            return True

    def reserved_call_delivery(self, delivery_id: str, claimed_at: float, attempt: int) -> dict[str, Any] | None:
        """Read only the exact durable sending lease and its immutable call plan."""
        with self._lock:
            row=self._connection.execute(
                "SELECT * FROM deliveries WHERE id=? AND status='sending' AND claimed_at=? AND attempt=?",
                (delivery_id,claimed_at,attempt)).fetchone()
            return dict(row) if row is not None and str(row['channel']).endswith('.call') else None

    def _call_problem_key(self, row: Mapping[str, Any]) -> str:
        incident_id = str(row["incident_id"])
        original = self._health_original_event(incident_id) or {}
        host = str(original.get("host_id") or "").strip()
        signal = str(original.get("signal_type") or "").strip().lower()
        if signal in {"cpu", "load", "cpu_load", "cpu_percent", "load_per_core"}:
            signal = "cpu-pressure"
        # A shared service is one outage observed by several nodes.  The phone
        # queue belongs to that service, not to the node that happened to
        # report it: the operator gets one escalation lifecycle for the
        # outage.  Every per-source record stays a record, and the repeat of
        # an unfinished escalation is still admitted for the shared service.
        service = self._shared_service_of(incident_id, original)
        if service:
            problem = ["service", service, signal or str(row.get("dedup_key") or "")]
        else:
            problem = ["host-signal", host, signal] if host and signal else ["dedup", str(row.get("collapse_key") or row["dedup_key"])]
        identity = [row["project"], row["recipient"], problem]
        return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()

    def _shared_service_of(self, incident_id: str, original: Mapping[str, Any] | None = None) -> str:
        """The shared target this episode declares, if it declares one."""
        lifecycle = self.incident_lifecycle(incident_id)
        group = lifecycle.get('group') if isinstance(lifecycle, Mapping) else None
        service = str((group or {}).get('service') or '').strip()
        if not service and original:
            service = str(original.get('service') or '').strip()
        return service[:128]

    def _reserve_problem_call(self, row: Mapping[str, Any], now: float) -> bool:
        """Share one durable call interval across episodes, channels and workers."""
        try:
            interval = float(self.get_runtime_setting("call_repeat_min_interval_seconds", "3600") or "3600")
        except (ValueError, TypeError):
            interval = 3600.0
        if not math.isfinite(interval) or interval < 0:
            interval = 3600.0
        key = self._call_problem_key(row)
        previous = self._connection.execute("SELECT last_attempt_at,last_delivery_id FROM call_problem_budgets WHERE scope_key=?", (key,)).fetchone()
        from .incident_call_chain import continuation, metadata, intended
        if continuation(self, row, previous, now):
            self._connection.execute('UPDATE call_problem_budgets SET last_delivery_id=? WHERE scope_key=?', (row['id'],key))
            self._audit(str(row['incident_id']), 'call_chain_continued', 'policy', {'delivery_id':row['id']})
            return True
        chain = metadata(row)
        if intended(row) and (chain is None or chain['index'] > 0):
            self._connection.execute("UPDATE deliveries SET status='cancelled',last_error=?,updated_at=? WHERE id=?", ("Нет подтверждения завершённого предыдущего звонка", now, row['id']))
            self._audit(str(row['incident_id']), 'call_chain_predecessor_invalid', 'policy', {'delivery_id':row['id']})
            return False
        last = float(previous["last_attempt_at"]) if previous else None
        if previous is None and interval > 0:
            # Bootstrap from actual prior attempts; deployment is not a new
            # permission to ring again. Quiet-hour cancellations do not count.
            history = self._connection.execute(
                "SELECT i.project,i.recipient,i.dedup_key,i.collapse_key,d.incident_id,d.claimed_at,d.created_at,d.updated_at FROM deliveries d JOIN incidents i ON i.id=d.incident_id "
                "WHERE i.project=? AND i.recipient=? AND d.channel LIKE '%.call' AND d.id!=? "
                "AND d.updated_at>=? AND d.status IN ('sending','sent','failed','uncertain',?) ORDER BY d.updated_at DESC",
                (row["project"], row["recipient"], row["id"], now-interval, RECONCILIATION_PENDING),
            )
            for candidate in history:
                if self._call_problem_key(dict(candidate)) == key:
                    last = float(candidate["claimed_at"] or candidate["created_at"])
                    break
        if interval > 0 and last is not None and now < last + interval:
            self._connection.execute("UPDATE deliveries SET status='cancelled',last_error=?,updated_at=? WHERE id=?", ("Повторный звонок об этой проблеме ограничен настройкой интервала", now, row["id"]))
            self._audit(str(row["incident_id"]), "call_rate_limited", "policy", {"delivery_id": row["id"], "next_allowed_at": last+interval, "interval_seconds": interval})
            return False
        self._connection.execute("INSERT INTO call_problem_budgets(scope_key,last_attempt_at,last_delivery_id) VALUES(?,?,?) ON CONFLICT(scope_key) DO UPDATE SET last_attempt_at=excluded.last_attempt_at,last_delivery_id=excluded.last_delivery_id", (key, now, row["id"]))
        return True

    def _schedule_next_policy_successor(self, row: sqlite3.Row, now: float, health: bool) -> bool:
        """Schedule the first non-Telegram successor when Health skips message repeats."""
        current_step = str(row["policy_step_id"])
        visited: set[str] = set()
        for _ in range(32):
            if current_step in visited:
                return False
            visited.add(current_step)
            successor = self._connection.execute(
                "SELECT step_id, platform, action, target_json FROM versioned_consumer_policy_stages "
                "WHERE consumer_id = ? AND revision = ? AND previous_step_id = ? AND enabled = 1",
                (row["consumer_id"], row["consumer_policy_revision"], current_step),
            ).fetchone()
            if successor is None:
                return False
            channel = f"{successor['platform']}.{successor['action']}"
            if health and channel.startswith("telegram."):
                current_step = str(successor["step_id"])
                continue
            delivery_id = self._schedule_delivery(
                str(row["incident_id"]),
                channel,
                f"step:{successor['step_id']}:repeat:1",
                now,
                json.loads(successor["target_json"]),
                str(successor["step_id"]),
                1,
            )
            return delivery_id is not None
        return False

    def _schedule_failure_neighbours(self, row: sqlite3.Row, now: float) -> None:
        """Fan a failed delivery out to the adjacent methods exactly once."""
        delivery_key = str(row["delivery_key"] or "")
        if ":failure-neighbour:" in delivery_key:
            return
        neighbours: list[tuple[str, sqlite3.Row]] = []
        policy_step_id = row["policy_step_id"]
        if policy_step_id is not None:
            policy = (row["consumer_id"], row["consumer_policy_revision"])
            current = self._connection.execute(
                "SELECT previous_step_id FROM versioned_consumer_policy_stages "
                "WHERE consumer_id=? AND revision=? AND step_id=? AND enabled=1",
                (*policy, policy_step_id),
            ).fetchone()
            if current is not None and current["previous_step_id"] is not None:
                previous = self._connection.execute(
                    "SELECT step_id, platform, action, target_json FROM versioned_consumer_policy_stages "
                    "WHERE consumer_id=? AND revision=? AND step_id=? AND enabled=1",
                    (*policy, current["previous_step_id"]),
                ).fetchone()
                if previous is not None:
                    neighbours.append(("previous", previous))
            successor = self._connection.execute(
                "SELECT step_id, platform, action, target_json FROM versioned_consumer_policy_stages "
                "WHERE consumer_id=? AND revision=? AND previous_step_id=? AND enabled=1",
                (*policy, policy_step_id),
            ).fetchone()
            if successor is not None:
                neighbours.append(("next", successor))
        else:
            profile = self._connection.execute(
                "SELECT profile_type FROM consumers WHERE id=?", (row["consumer_id"],)
            ).fetchone()
            ladder = ("telegram.main", "matrix.call", "android.phone.call")
            channel = str(row["channel"])
            if profile is not None and str(profile["profile_type"]) == "builtin" and channel in ladder:
                index = ladder.index(channel)
                for relation, neighbour_index in (("previous", index - 1), ("next", index + 1)):
                    if 0 <= neighbour_index < len(ladder):
                        neighbour_channel = ladder[neighbour_index]
                        neighbours.append((relation, {
                            "step_id": None,
                            "platform": neighbour_channel.rsplit(".", 1)[0],
                            "action": neighbour_channel.rsplit(".", 1)[1],
                            "target_json": "{}",
                        }))
        for relation, neighbour in neighbours:
            channel = f"{neighbour['platform']}.{neighbour['action']}"
            self._schedule_delivery(
                str(row["incident_id"]),
                channel,
                f"failure-neighbour:{row['id']}:{relation}",
                now,
                json.loads(str(neighbour["target_json"] or "{}")),
            )

    def _wake_card_dependants(self, row: Mapping[str, Any], outcome: str,
                              result: Mapping[str, Any] | None, now: float) -> None:
        """Wake observers after a receipt or definitive removal of an obstruction.

        Caller has recorded the outcome under the delivery claim fence. Only
        queued dependants are touched; UNKNOWN originals are never replayed.
        Reservation still checks for any other sending/uncertain obstruction.
        """
        channel = str(row['channel'])
        if not channel.startswith('telegram.') or channel.endswith('.call'):
            return
        receipt = (outcome == 'sent' and isinstance(result, Mapping)
                   and result.get('message_id') and not result.get('card_deleted'))
        if outcome not in {'failed', 'cancelled', 'superseded'} and not receipt:
            return
        from .delivery_retry import CARD_RECEIPT_PENDING
        owner_id = self.telegram_card_owner(str(row['incident_id']))
        self._connection.execute(
            "UPDATE deliveries SET due_at=?,updated_at=? WHERE status='queued' AND last_error=? "
            "AND channel LIKE 'telegram.%' AND channel NOT LIKE '%.call' "
            "AND incident_id IN (SELECT id FROM incidents WHERE id=? OR telegram_card_owner_id=?)",
            (now, now, CARD_RECEIPT_PENDING, owner_id, owner_id))

    def complete_delivery(self, delivery_id: str, outcome: str, error: str | None = None, retry_after_seconds: float = 30, claimed_at: float | None = None, attempt: int | None = None, result: Mapping[str, Any] | None = None, schedule_failure_neighbours: bool = True, reconciliation: bool = False, expected_result_json: str | None = None) -> None:
        """Mark one claim sent, cancelled, or safely queued for a future retry."""
        if outcome not in ("sent", "failed", "cancelled", "retry", "uncertain", RECONCILIATION_PENDING, "superseded"):
            raise ValidationError("delivery outcome must be sent, failed, cancelled, retry, reconciliation_pending, or superseded")
        if outcome == "uncertain":
            outcome = RECONCILIATION_PENDING
        now = time.time()
        safe_error = " ".join((error or "").replace("\x00", "").splitlines())[-1000:] or None
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT d.id, d.status, d.claimed_at, d.attempt, d.incident_id, d.channel, d.delivery_key, d.updated_at, d.created_at, "
                "d.policy_step_id, d.repeat_number, d.target_json, d.last_error, i.state, i.consumer_id, "
                "i.consumer_policy_revision, i.event_type "
                "FROM deliveries d JOIN incidents i ON i.id = d.incident_id WHERE d.id = ?", (delivery_id,),
            ).fetchone()
            if row is None:
                raise ValidationError("delivery not found")
            try:
                delivery_target = json.loads(row["target_json"] or "{}")
            except json.JSONDecodeError:
                delivery_target = {}
            from .weekly_digest import is_digest, mark_sent
            digest = is_digest(row['incident_id'], row['event_type'], delivery_target)
            if digest:
                schedule_failure_neighbours = False
            pending_question_clear = (delivery_target.get("repair_question_clear_job_id")
                                      if isinstance(delivery_target, dict) else None)
            if reconciliation and str(row["status"]) != RECONCILIATION_PENDING:
                return
            from .incident_call_chain import metadata, receipt_projection, advance, fallback_evidence
            from .reconciliation_policy import RECONCILIATION_TTL_SECONDS
            chain = metadata(row)
            # Only the day limit, checked here, may end a fenced attempt.
            day_limit_end = (reconciliation and outcome == 'failed'
                             and now - float(row['created_at']) >= RECONCILIATION_TTL_SECONDS)
            if chain and reconciliation and outcome == RECONCILIATION_PENDING:
                # Query-only readback must not restart the grace period.
                now = row['updated_at']
            if chain is not None and str(row['status']) not in {'claimed','sending',RECONCILIATION_PENDING}:
                return
            if (chain is not None and 'fenced_plan' in chain and row['channel'] in {'matrix.call','telegram.call'}
                    and reconciliation and not day_limit_end):
                return
            if (chain is not None and 'fenced_plan' in chain and row['channel'] in {'matrix.call','telegram.call'}
                    and row['status']=='sending' and outcome=='retry'):
                # A reserved versioned call may already have reached UserIO.
                # A generic retry must never reopen its admission or close.
                outcome=RECONCILIATION_PENDING
                result={'answered':None,'uncertain':True,'status':'unknown','error':'fenced_retry_blocked'}
                safe_error='Результат звонка неизвестен; повтор остановлен'
            bounded_result = receipt_projection(result) if chain is not None else result
            if (chain is not None and 'fenced_plan' in chain and row['channel'] in {'matrix.call','telegram.call'}
                    and isinstance(bounded_result, Mapping) and bounded_result.get('receipt_type')
                    and (row['status']!='sending' or claimed_at is None or attempt is None or reconciliation)
                    and not day_limit_end):
                # A versioned receipt only belongs to the exact newly reserved
                # sending lease. Neither unreserved work nor crash readback may
                # consume it or create another channel.
                return
            if (chain is not None and 'fenced_plan' in chain and row['channel'] in {'matrix.call','telegram.call'}
                    and outcome=='failed' and row['status']=='sending'
                    and isinstance(result,Mapping) and (result.get('receipt_type') or result.get('safe_to_fallback') is True)
                    and not fallback_evidence(row,result)):
                # Validate the raw proof before the lossy diagnostic projection;
                # projection must not convert an invalid receipt into authority.
                outcome=RECONCILIATION_PENDING
                bounded_result={'answered':None,'uncertain':True,'status':'unknown','error':'invalid_fenced_receipt'}
                safe_error='Результат звонка не подтверждён'
            direct_diagnosis = (str(row['channel']) == 'gptadmin.agent:health-diagnosis'
                                and isinstance(bounded_result, Mapping)
                                and bounded_result.get('route_id') in LOOP_ROUTES)
            result_json = json.dumps(dict(bounded_result), ensure_ascii=False, sort_keys=True) if isinstance(bounded_result, Mapping) else None
            pulled_report = isinstance(bounded_result, Mapping) and bounded_result.get('route_id') in LOOP_ROUTES
            if result_json is not None and not direct_diagnosis and not pulled_report:
                result_json = result_json[:4000]
            if str(row["status"]) == "cancelled":
                return
            if outcome == "retry" and str(row["status"]) not in {"claimed", "sending"}:
                return
            if outcome == "retry":
                # The attempt count of the authoritative row decides the ceiling:
                # a claim that buffers its own increment must not buy extra
                # attempts. A policy step never repeats beyond its own ceiling,
                # so a failing dependency ends the step instead of looping.
                ceiling = self.delivery_attempt_ceiling(row)
                if ceiling is not None and int(row["attempt"] or 0) >= ceiling:
                    outcome = "failed"
                    safe_error = safe_error or "the policy step reached its attempt ceiling"
            if (claimed_at is not None or attempt is not None) and str(row["status"]) not in {"claimed", "sending"}:
                return
            if claimed_at is not None and float(row["claimed_at"] or 0) != float(claimed_at):
                return
            if attempt is not None and int(row["attempt"] or 0) != int(attempt):
                return
            if outcome in ("sent", "failed", "retry") and str(row["state"]) not in DELIVERABLE_STATES and not _is_session_notice(row) and not (str(row["channel"]).startswith("gptadmin.agent:") and row["state"] == "acknowledged") and not (outcome in {"sent", "failed"} and (row["status"] == "sending" or (reconciliation and direct_diagnosis))):
                outcome = "cancelled"
                safe_error = safe_error or "incident is no longer active"
            if outcome == "retry":
                self._connection.execute("UPDATE deliveries SET status = 'queued', due_at = ?, last_error = ?, updated_at = ? WHERE id = ?", (now + max(1, retry_after_seconds), safe_error, now, delivery_id))
            else:
                if expected_result_json is not None:
                    updated = self._connection.execute("UPDATE deliveries SET status = ?, last_error = ?, result_json = COALESCE(?, result_json), updated_at = ? WHERE id = ? AND status = ? AND result_json = ?", (outcome, safe_error, result_json, now, delivery_id, RECONCILIATION_PENDING, expected_result_json))
                    if updated.rowcount != 1:
                        return
                else:
                    self._connection.execute("UPDATE deliveries SET status = ?, last_error = ?, result_json = COALESCE(?, result_json), updated_at = ? WHERE id = ?", (outcome, safe_error, result_json, now, delivery_id))
            if pending_question_clear and outcome == "sent" and isinstance(result, Mapping) and result.get("chat_id") and result.get("message_id"):
                repair_job_id = str(pending_question_clear)
                self._schedule_delivery(
                    str(row["incident_id"]), "telegram.main", f"repair.question.clear:{repair_job_id}", now,
                    {"incident_card": {"chat_id": str(result["chat_id"]), "message_id": int(result["message_id"])},
                     "health_outcome": {"status": "resolved"}, "owner_question": True,
                     "repair_question_clear": True, "plain_after_refusal": True},
                )
            self._wake_card_dependants(row, outcome, result, now)
            if outcome == 'sent' and isinstance(result, Mapping) and result.get('card_deleted'):
                self._audit(str(row['incident_id']), 'telegram_card_deleted', 'worker',
                            {'chat_id': result['chat_id'], 'message_id': result['message_id'], 'delivery_id': delivery_id})
            if outcome == 'sent' and not digest and str(row['channel']).startswith('telegram.') and not str(row['channel']).endswith('.call') and not row['delivery_key'].endswith(':calls-missed') and isinstance(result, Mapping) and result.get('message_id') and not result.get('card_deleted'):
                if not result.get('coalesced'):
                    self._connection.execute("UPDATE incidents SET telegram_card_updated_at=?,telegram_card_projection=COALESCE(?,telegram_card_projection) WHERE id=?",
                                             (now, result.get('card_projection'), self.telegram_card_owner(str(row['incident_id']))))
                self._connection.execute("UPDATE human_requests SET telegram_chat_id=?,telegram_message_id=? "
                                         "WHERE incident_id=? AND kind='user' AND telegram_message_id IS NULL",
                                         (str(result['chat_id']), int(result['message_id']), row['incident_id']))
                if row['state'] in {'resolved', 'acknowledged'} and not result.get('coalesced') and not _is_session_notice(row):
                    self.queue_incident_card_refresh(str(row['incident_id']), now)
            if chain is not None:
                advance(self, row, outcome, bounded_result, now)
            elif (outcome in {"failed", "retry"} and schedule_failure_neighbours
                  and str(row["state"]) in DELIVERABLE_STATES and not _is_session_notice(row)):
                if outcome == "failed" and isinstance(result, Mapping):
                    from .call_outcomes import schedule_refused
                    schedule_refused(self, row, result)
                self._schedule_failure_neighbours(row, now)
            if chain is None and outcome == "sent" and row["policy_step_id"] is not None and str(row["state"]) in DELIVERABLE_STATES:
                try:
                    step = self._connection.execute(
                        "SELECT platform, action, target_json, retry_interval_seconds, max_repeats "
                        "FROM versioned_consumer_policy_stages "
                        "WHERE consumer_id = ? AND revision = ? AND step_id = ? AND enabled = 1",
                        (row["consumer_id"], row["consumer_policy_revision"], row["policy_step_id"]),
                    ).fetchone()
                    repeat_number = int(row["repeat_number"] or 1)
                    is_health = str(row["event_type"] or "").startswith("health.")
                    if step is not None and repeat_number < int(step["max_repeats"]):
                        next_channel = f"{step['platform']}.{step['action']}"
                        if next_channel.startswith("telegram.") and (
                                is_health or self._is_single_message_incident(str(row["incident_id"]))):
                            self._schedule_next_policy_successor(row, now, is_health)
                        else:
                            self._schedule_delivery(
                                str(row["incident_id"]), next_channel,
                                f"step:{row['policy_step_id']}:repeat:{repeat_number + 1}",
                                now + float(step["retry_interval_seconds"]), json.loads(step["target_json"]),
                                str(row["policy_step_id"]), repeat_number + 1,
                            )
                    elif step is not None:
                        self._schedule_next_policy_successor(row, now, is_health)
                except Exception as followup_error:
                    self._audit(
                        str(row["incident_id"]),
                        "delivery_followup_failed",
                        "worker",
                        {"delivery_id": delivery_id, "error": str(followup_error)[:1000]},
                    )
            self._audit(str(row["incident_id"]), f"delivery_{outcome}", "worker", {"delivery_id": delivery_id, "error": safe_error})
            if digest and outcome == 'sent':
                mark_sent(self, str(row['incident_id']), now, delivery_target, result)
            # A failed executor launch escalates regardless of the incident's
            # review state: the owner policy is about the executor, not the card.
            # A receipt that merely ran out is no news about launches today, and
            # a worker whose session ran and could not finish was launched: its
            # incident's own card tells the owner, no phone rings.
            launch_failure = row if (outcome == "failed" and str(row["channel"]).startswith("gptadmin.agent:")
                                     and safe_error and not day_limit_end
                                     and not (isinstance(result, Mapping) and result.get('agent_receipt'))) else None
        if launch_failure:
            # A failed shared executor route is a platform emergency, outside
            # the scheduling transaction to respect the store lock.
            try:
                self._schedule_executor_launch_failure(launch_failure, now)
            except Exception as escalation_error:
                self._audit(str(launch_failure["incident_id"]), "executor_escalation_failed", "worker",
                            {"delivery_id": str(launch_failure["id"]), "error": str(escalation_error)[:1000]})

    def _schedule_executor_launch_failure(self, source_row: Mapping[str, Any], now: float) -> None:
        """One platform incident per executor route, host and recipient."""
        source = self._connection.execute(
            "SELECT project, recipient, consumer_id FROM incidents WHERE id = ?", (source_row["incident_id"],)).fetchone()
        if source is None:
            return
        host = socket.gethostname()
        route = str(source_row["channel"])
        # Preserve explicit recipient routes, including isolated Matrix QA.
        # A platform failure cannot escape a consumer's communication policy.
        consumer_id = source['consumer_id']
        consumer = self._connection.execute("SELECT profile_type FROM consumers WHERE id=?", (consumer_id,)).fetchone() if consumer_id else None
        scoped_consumer = str(consumer_id) if consumer is not None and consumer['profile_type'] == 'custom' else None
        family = hashlib.sha256((host + "/" + route + "/" + (scoped_consumer or '')).encode()).hexdigest()[:24]
        event = {
            "schema": "notify.event.v1", "kind": "incident", "severity": "emergency",
            "project": str(source["project"]) if scoped_consumer else "noticeplace", "recipient": str(source["recipient"] or "me"),
            "title": "Notice Place: не запускается автоматическое исправление",
            "body": "Не удалось запустить исполнителя. Связанные неисправности остаются без "
                    "автоматического исправления. Требуется восстановить запуск исполнителей; "
                    "сведения о сбоях собраны в этой карточке.",
            "dedup_key": f"executor-launch-failed/{family}",
            "source_id": "executor-launch-guard", "host_id": host,
            "signal_type": "agent-spawn", "correlation_id": family,
            "event_type": "executor.launch_failed",
            "health_context": {"source_incident_id": str(source_row["incident_id"]),
                               "source_delivery_id": str(source_row["id"]), "executor_route": route},
        }
        try:
            self.create_event(self._STORE_TOKEN, f"executor-launch-failed/{source_row['id']}", event,
                              _internal_consumer_id=scoped_consumer)
        except IdempotencyConflict:
            pass

    def publish_executor_outcome_digest(self, now: float | None = None) -> int | None:
        """Compatibility for installed workers; successful repair stays internal.

        Owner policy 2026-11-07 replaces unsolicited hourly success digests.
        Keep the entry point while old worker versions complete their rollout.
        """
        return None

    def record_health_delivery_migrated(self, source_delivery_id: str, receipt: Mapping[str, Any], actor: str = "health-workflow") -> None:
        """Persist proof that an existing Telegram Health message was edited in place."""
        result_json = json.dumps(dict(receipt), ensure_ascii=False, sort_keys=True)[:4000]
        now = time.time()
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT incident_id, status, channel FROM deliveries WHERE id = ?",
                (source_delivery_id,),
            ).fetchone()
            if row is None:
                raise ValidationError("source delivery not found")
            if str(row["status"]) != "sent" or not str(row["channel"]).startswith("telegram.") or str(row["channel"]).endswith(".call"):
                raise ValidationError("source delivery is not a sent Telegram delivery")
            # The sent receipt is history and owns first-message selection.
            # A late edit must not change its message identity or send time.
            self._connection.execute('UPDATE incidents SET telegram_card_updated_at=?,telegram_card_projection=COALESCE(?,telegram_card_projection) WHERE id=?',
                                     (now, receipt.get('card_projection'), self.telegram_card_owner(str(row['incident_id']))))
            self._audit(
                str(row["incident_id"]),
                "health.legacy_card_migrated",
                actor,
                {"source_delivery_id": source_delivery_id, "receipt": dict(receipt)},
            )

    def _transition(self, incident_id: str, state: str, actor: str, snoozed_until: float | None = None) -> dict[str, Any]:
        """Apply an incident transition and cancel future alerts when appropriate."""
        with self._lock, self._connection:
            incident = self.get_incident(incident_id)
            if incident is None:
                raise ValidationError("incident not found")
            if incident['state'] == 'discarded':
                raise ValidationError("discarded incident is terminal")
            now = time.time()
            if state == "acknowledged":
                self._connection.execute("UPDATE incidents SET state = ?, acknowledged_at = ?, snoozed_until = NULL, updated_at = ? WHERE id = ?", (state, now, now, incident_id))
                self._connection.execute("UPDATE deliveries SET status = 'cancelled', updated_at = ? WHERE incident_id = ? AND channel NOT LIKE 'gptadmin.agent:%' AND status IN ('queued', 'claimed') AND NOT " + _SESSION_NOTICE_SQL, (now, incident_id))
            elif state == "resolved":
                self._connection.execute("UPDATE incidents SET state = ?, resolved_at = ?, snoozed_until = NULL, updated_at = ? WHERE id = ?", (state, now, now, incident_id))
                pending_questions = self._connection.execute("SELECT request_id FROM human_requests WHERE incident_id=? AND state='pending' AND kind='user'", (incident_id,)).fetchall()
                self._connection.execute("UPDATE human_requests SET state='cancelled',cancelled_at=?,cancelled_by=? WHERE incident_id=? AND state='pending' AND kind='user'",
                                         (now, 'incident-closure:'+actor[:100], incident_id))
                for question in pending_questions:
                    self._audit(incident_id, 'native_question_withdrawn', actor, {'request_id': question['request_id'], 'reason': 'Связанный инцидент закрыт'})
                self._connection.execute("UPDATE human_request_completions SET state='cancelled',reason='Связанный инцидент закрыт',updated_at=? "
                                         "WHERE request_id IN (SELECT request_id FROM human_requests WHERE incident_id=?) AND state IN ('pending','retryable')",
                                         (now, incident_id))
                self._connection.execute("UPDATE deliveries SET status = 'cancelled', updated_at = ? WHERE incident_id = ? AND status IN ('queued', 'claimed') AND NOT (channel='web.push' AND json_extract(target_json,'$.state')='resolved') AND NOT " + _SESSION_NOTICE_SQL, (now, incident_id))
                self._connection.execute(
                    "UPDATE deliveries SET status = 'cancelled', updated_at = ? WHERE incident_id = ? "
                    "AND status IN ('queued', 'claimed') AND json_type(target_json, '$.health_outcome') = 'object' "
                    "AND COALESCE(json_extract(target_json, '$.health_outcome.status'), '') NOT IN ('resolved', 'recovered')",
                    (now, incident_id),
                )
                from .repair_pull_store import dismiss_repair_questions
                dismiss_repair_questions(self, incident_id, now)
            else:
                self._connection.execute("UPDATE incidents SET state = ?, snoozed_until = ?, updated_at = ? WHERE id = ?", (state, snoozed_until, now, incident_id))
            self._audit(incident_id, f"incident_{state}", actor, {"snoozed_until": snoozed_until})
            if state == 'resolved':
                from .web_push import schedule
                schedule(self, incident_id, now, resolved=True)
                from .telegram_cleanup import enabled
                if enabled(self, incident['project']) and self.original_telegram_card(incident_id):
                    self.queue_incident_card_refresh(incident_id, now)
            return self.get_incident(incident_id) or {}

    def acknowledge(self, incident_id: str, actor: str) -> dict[str, Any]:
        """Explicitly ACK an active incident and cancel future escalation."""
        existing = self.get_incident(incident_id)
        if existing is not None and existing["state"] == "acknowledged":
            return existing
        result = self.acknowledge_if_active(incident_id, actor)
        if result is None:
            raise ValidationError("cannot acknowledge an inactive incident")
        return result

    def bind_matrix_reply(self, reply_event_id: str, reply_to_event_id: str, sender: str, room_id: str, answer: str = "") -> dict[str, Any]:
        """Bind one verified Matrix answer to the incident of the notice it answers.

        The binding is resolved from the notice that the answer answers: the
        delivery record of the sent Matrix message, its incident, its consumer
        and the explicit route of that consumer. An answer that answers no
        known notice, that arrives in another room, or that comes from an
        identity the route does not declare as a sender binds nothing. One
        answer event is consumed once, so a repeat never acknowledges twice
        and never emits a second event.
        """
        reply_event_id = str(reply_event_id or "").strip()
        reply_to_event_id = str(reply_to_event_id or "").strip()
        sender = str(sender or "").strip()
        room_id = str(room_id or "").strip()
        answer = str(answer or "")
        if not reply_event_id or not reply_to_event_id or not sender or not room_id:
            raise ValidationError("a matrix reply needs an event, an answered notice, a sender and a room")
        with self._lock:
            delivery = self._connection.execute(
                "SELECT id, incident_id FROM deliveries WHERE channel LIKE 'matrix.%' AND status = 'sent' "
                "AND json_extract(result_json, '$.event_id') = ? ORDER BY updated_at DESC LIMIT 1",
                (reply_to_event_id,),
            ).fetchone()
            if delivery is None:
                raise ValidationError("the reply answers no known Matrix notice")
            incident_id = str(delivery["incident_id"])
            incident = self._connection.execute(
                "SELECT id, consumer_id, state FROM incidents WHERE id = ?", (incident_id,)
            ).fetchone()
            if incident is None:
                raise ValidationError("the answered notice has no incident")
            consumer_id = str(incident["consumer_id"] or "")
            scope = self.incident_matrix_scope(incident_id)
            if scope is None:
                raise ValidationError("the incident has no explicit Matrix route")
            if room_id != scope["room_id"]:
                raise ValidationError("the reply room is outside the explicit route")
            senders = set(scope["senders"])
            if not senders:
                raise ValidationError("the explicit Matrix route declares no sender")
            if sender not in senders:
                raise ValidationError("the reply sender is not a declared sender")
            now = time.time()
            with self._connection:
                try:
                    self._connection.execute(
                        "INSERT INTO matrix_reply_receipts(reply_event_id, delivery_id, incident_id, consumer_id, sender, room_id, bound_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (reply_event_id, str(delivery["id"]), incident_id, consumer_id, sender, room_id, now),
                    )
                except sqlite3.IntegrityError:
                    # The answer was already consumed: no second acknowledgement,
                    # no second event, and no new audit.
                    stored = self._connection.execute(
                        "SELECT delivery_id, incident_id FROM matrix_reply_receipts WHERE reply_event_id = ?",
                        (reply_event_id,),
                    ).fetchone()
                    current = self._connection.execute(
                        "SELECT state FROM incidents WHERE id = ?", (incident_id,)
                    ).fetchone()
                    return {
                        "bound": False,
                        "idempotent": True,
                        "incident_id": incident_id,
                        "delivery_id": str(delivery["id"]),
                        "state": str(current["state"]) if current else "unknown",
                        "actor": f"matrix:{sender}",
                        "reply_event_id": reply_event_id,
                    }
                state = str(incident["state"])
                bound = False
                if state in DELIVERABLE_STATES:
                    acknowledged = self._transition(incident_id, "acknowledged", f"matrix:{sender}")
                    bound = True
                    state = str(acknowledged.get("state") or state)
                self._audit(incident_id, "matrix_reply_bound", f"matrix:{sender}", {
                    "reply_event_id": reply_event_id,
                    "reply_to_event_id": reply_to_event_id,
                    "delivery_id": str(delivery["id"]),
                    "sender": sender,
                    "room_id": room_id,
                    "answer_sha256": hashlib.sha256(answer.encode("utf-8")).hexdigest() if answer else None,
                })
            return {
                "bound": bound,
                "idempotent": False,
                "incident_id": incident_id,
                "delivery_id": str(delivery["id"]),
                "state": state,
                "actor": f"matrix:{sender}",
                "reply_event_id": reply_event_id,
            }

    def replace_consumer_policy(
        self, consumer_id: str, policy: list[Mapping[str, Any]], actor: str, *, expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Publish the next policy revision and retain the policy of existing incidents."""
        consumer_id = str(consumer_id or "").strip()
        if not consumer_id:
            raise ValidationError("consumer id is required")
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValidationError("invalid consumer policy revision")
        normalized_policy = self._validate_consumer_policy(policy)
        with self._lock, self._connection:
            # The mesh context already holds the writer lease. SQLite otherwise
            # waits until the first mutation, after the revision read below.
            if isinstance(self._connection, sqlite3.Connection):
                self._connection.execute("BEGIN IMMEDIATE")
            consumer = self._connection.execute(
                "SELECT project, profile_type, policy_revision FROM consumers WHERE id = ?", (consumer_id,)
            ).fetchone()
            if consumer is None:
                raise ValidationError("consumer not found")
            if str(consumer["profile_type"] or "custom") == "builtin":
                raise ValidationError("a builtin profile policy cannot be replaced")
            previous_revision = consumer["policy_revision"]
            if expected_revision is not None and previous_revision != expected_revision:
                raise IdempotencyConflict("consumer policy changed; reload before saving")
            revision = previous_revision + 1
            stage_columns = ", ".join(_POLICY_STAGE_COLUMNS)
            self._connection.execute(
                f"INSERT INTO consumer_policy_history(revision, {stage_columns}) "
                f"SELECT ?, {stage_columns} FROM consumer_policy_stages WHERE consumer_id = ?",
                (previous_revision, consumer_id),
            )
            self._connection.execute("DELETE FROM consumer_policy_stages WHERE consumer_id = ?", (consumer_id,))
            self._insert_consumer_policy(consumer_id, normalized_policy)
            self._connection.execute(
                "UPDATE consumers SET policy_revision = ?, updated_at = ? WHERE id = ?",
                (revision, time.time(), consumer_id),
            )
            self._audit(None, "consumer_policy_updated", str(actor or "operator"), {
                "consumer_id": consumer_id,
                "project": str(consumer["project"]),
                "previous_revision": previous_revision,
                "revision": revision,
                "stages": [
                    {"step_id": stage.get("step_id"), "platform": stage.get("platform"), "action": stage.get("action")}
                    for stage in normalized_policy
                ],
            })
            return self.get_consumer(consumer_id) or {}

    def acknowledge_if_active(self, incident_id: str, actor: str) -> dict[str, Any] | None:
        """ACK only an open or snoozed incident; never resurrect a resolved one."""
        with self._lock, self._connection:
            incident = self.get_incident(incident_id)
            if incident is None:
                raise ValidationError("incident not found")
            if incident["state"] not in DELIVERABLE_STATES:
                return None
            return self._transition(incident_id, "acknowledged", actor)

    def acknowledge_phone_receipt(self, call_id: str) -> dict[str, Any] | None:
        """Bind a voice ACK only to a durable receipt of that exact phone call."""
        if not call_id or len(call_id) > 128:
            return None
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT incident_id FROM deliveries WHERE channel IN ('phone.call', 'android.phone.call') "
                "AND (json_extract(result_json, '$.call_id') = ? OR json_extract(result_json, '$.receipt_id') = ?) "
                "ORDER BY created_at DESC LIMIT 1",
                (call_id, call_id),
            ).fetchone()
            if row is None:
                return None
            incident = self.get_incident(str(row["incident_id"]))
            if incident is not None and incident["state"] == "acknowledged":
                return incident
            return self.acknowledge_if_active(str(row["incident_id"]), f"phone:{call_id}")

    def resolve(self, incident_id: str, actor: str) -> dict[str, Any]:
        """Resolve an incident and prevent future delivery from its prior state."""
        self._require_health_resolution_gate(incident_id)
        return self._transition(incident_id, "resolved", actor)

    def snooze(self, incident_id: str, until_epoch: float, actor: str) -> dict[str, Any]:
        """Temporarily defer pending delivery; raises ValidationError for past times."""
        if until_epoch <= time.time():
            raise ValidationError("snooze deadline must be in the future")
        return self._transition(incident_id, "snoozed", actor, until_epoch)

    def claim_telegram_update(self, update_id: int) -> bool:
        """Claim a Bot API update once so retries cannot repeat its action."""
        with self._lock, self._connection:
            cursor = self._connection.execute(
                "INSERT OR IGNORE INTO telegram_updates(update_id, created_at) VALUES (?, ?)",
                (update_id, time.time()),
            )
            return cursor.rowcount == 1

    def telegram_update_offset(self) -> int:
        """Return the first Bot API update not durably processed yet."""
        value = self.get_runtime_setting("telegram_update_offset", "0")
        try:
            return max(0, int(value or "0"))
        except ValueError:
            return 0

    def release_telegram_update(self, update_id: int) -> None:
        """Release a failed update so the same offset can be processed again."""
        with self._lock, self._connection:
            self._connection.execute("DELETE FROM telegram_updates WHERE update_id = ?", (update_id,))

    def complete_telegram_update(self, update_id: int) -> None:
        """Advance the durable Bot API offset only after successful processing."""
        if update_id < 0:
            raise ValidationError("Telegram update id must not be negative")
        next_offset = update_id + 1
        with self._lock, self._connection:
            row = self._connection.execute(
                "SELECT value FROM runtime_settings WHERE key = 'telegram_update_offset'"
            ).fetchone()
            try:
                current = int(row["value"]) if row is not None else 0
            except ValueError:
                current = 0
            if next_offset > current:
                self._connection.execute(
                    "INSERT INTO runtime_settings(key, value, updated_at) VALUES ('telegram_update_offset', ?, ?) "
                    "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                    (str(next_offset), time.time()),
                )

    @staticmethod
    def _explicit_agent_prelaunch_negative(receipt: Mapping[str, Any], incident_id: str) -> bool:
        """Recognize the trusted helper's explicit negative, never empty sessions."""
        from .prelaunch_receipt import valid_prelaunch_negative
        def identity(value):
            return isinstance(value, str) and bool(value.strip()) and len(value) <= 128 and not any(ord(c) < 32 or ord(c) == 127 for c in value)
        return bool(receipt.get('status') == 'completed' and identity(receipt.get('job_id'))
                    and identity(receipt.get('route_id'))
                    and valid_prelaunch_negative(receipt.get('agent_receipt'), incident_id))

    def _manual_prelaunch_retry_allowed(self, delivery: Mapping[str, Any], incident_id: str) -> bool:
        if delivery['status'] != 'sent' or not delivery['result_json']:
            return False
        try:
            proof = json.loads(delivery['result_json'])
            if (not isinstance(proof, Mapping) or proof.get('schema') != 'notify.agent-prelaunch.v1'
                    or proof.get('delivery_id') != delivery['id'] or proof.get('incident_id') != incident_id
                    or proof.get('agent_job') != HEALTH_DIAGNOSIS_AGENT_JOB
                    or not self._explicit_agent_prelaunch_negative(proof, incident_id)):
                return False
        except Exception:
            return False
        return True

    def apply_telegram_action(self, incident_id: str, action: str, actor: str, telegram_message: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Apply an authorized compact Telegram control action to one active incident."""
        if action in {"mute", "unmute"}:
            # The owner-facing «Отключить такие» covers the source's varying
            # keys (fail2ban embeds every banned IP), unlike the exact API.
            result = self.set_incident_notifications_muted(incident_id, action == "mute", actor, scope="source")
            return {"action": action, "state": "muted" if result["notifications_muted"] else "enabled", **result}
        if action == "ack":
            result = self.acknowledge_if_active(incident_id, actor)
            return {"action": action, "state": result["state"] if result else "inactive"}
        if action == "snz":
            incident = self.get_incident(incident_id)
            if incident is None or incident["state"] not in DELIVERABLE_STATES:
                return {"action": action, "state": "inactive"}
            result = self.snooze(incident_id, time.time() + 900, actor)
            return {"action": action, "state": result["state"]}
        if action == "ask":
            incident = self.get_incident(incident_id)
            if incident is None:
                raise ValidationError("incident not found")
            with self._lock, self._connection:
                self._audit(incident_id, "telegram_ask_requested", actor, {})
            return {"action": action, "state": incident["state"]}
        if action == "ai":
            incident = self.get_incident(incident_id)
            if incident is None:
                raise ValidationError("incident not found")
            if incident["state"] not in (*DELIVERABLE_STATES, 'acknowledged'):
                return {"action": action, "state": "inactive", "idempotent": True, "agent_job_delivery_id": None}
            with self._lock, self._connection:
                now = time.time()
                previous = self._connection.execute(
                    "SELECT id, status, result_json FROM deliveries WHERE incident_id = ? AND channel = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
                    (incident_id, f"gptadmin.agent:{HEALTH_DIAGNOSIS_AGENT_JOB}"),
                ).fetchone()
                prelaunch_retry = previous is not None and self._manual_prelaunch_retry_allowed(previous, incident_id)
                restarted = previous is not None and (str(previous["status"]) in {"failed", "cancelled"} or prelaunch_retry)
                if restarted:
                    generation = int(self._connection.execute(
                        "SELECT COUNT(*) AS count FROM deliveries WHERE incident_id = ? AND channel = ?",
                        (incident_id, f"gptadmin.agent:{HEALTH_DIAGNOSIS_AGENT_JOB}"),
                    ).fetchone()["count"])
                    delivery_id = self._schedule_delivery(
                        incident_id,
                        f"gptadmin.agent:{HEALTH_DIAGNOSIS_AGENT_JOB}",
                        f"incident:manual:{generation}",
                        now,
                        self._health_agent_delivery_target(),
                    )
                else:
                    delivery_id = str(previous["id"]) if previous is not None else self._schedule_delivery(incident_id, f"gptadmin.agent:{HEALTH_DIAGNOSIS_AGENT_JOB}", "incident", now, self._health_agent_delivery_target())
                if isinstance(telegram_message, Mapping) and (previous is None or restarted):
                    chat = telegram_message.get("chat")
                    message_id = telegram_message.get("message_id")
                    if isinstance(chat, Mapping) and chat.get("id") and isinstance(message_id, int) and message_id > 0:
                        card = {"chat_id": str(chat["id"]), "message_id": message_id,
                                "text": str(telegram_message.get("text") or "")[:4096],
                                "entities": telegram_message.get("entities") if isinstance(telegram_message.get("entities"), list) else []}
                        self._merge_delivery_target(str(delivery_id), {"ai_card": card})
                self._audit(
                    incident_id,
                    "telegram_ai_requested",
                    actor,
                    {"delivery_id": delivery_id, "idempotent": previous is not None and not restarted, "restarted": restarted, "prelaunch_not_attempted": prelaunch_retry, "previous_delivery_id": str(previous["id"]) if previous else None},
                )
            return {"action": action, "state": incident["state"], "idempotent": previous is not None and not restarted, "restarted": restarted, "agent_job_delivery_id": delivery_id}
        raise ValidationError("unsupported Telegram action")

    def manual_ai_card(self, incident_id: str) -> dict[str, Any] | None:
        """Recover the clicked card from the durable manual diagnosis request."""
        with self._lock:
            row = self._connection.execute(
                "SELECT target_json FROM deliveries WHERE incident_id=? AND channel=? "
                "AND json_type(target_json, '$.ai_card')='object' ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (incident_id, f"gptadmin.agent:{HEALTH_DIAGNOSIS_AGENT_JOB}"),
            ).fetchone()
        card = json.loads(row["target_json"])["ai_card"] if row else None
        if card and self._skips_private_cards() and self._is_operator_private_chat(card.get("chat_id")):
            return None
        return card

    def _skips_private_cards(self) -> bool:
        """Cards left in a private chat are abandoned once the default chat is a group."""
        default_chat = os.environ.get("TELEGRAM_CHAT_ID", "")
        return bool(default_chat) and not self._is_operator_private_chat(default_chat)

    def original_telegram_card(self, incident_id: str, include_private: bool = False) -> dict[str, Any] | None:
        """Use the first confirmed send from any stage, never uncertain routing.

        A card left in an operator's private chat is not continued once the
        default chat is a group: the next update opens a new card in the group.
        """
        skip_private = not include_private and self._skips_private_cards()
        with self._lock:
            owner_id = self.telegram_card_owner(incident_id)
            rows = self._connection.execute(
                # +status: look up by incident, never walk every sent delivery.
                "SELECT result_json FROM deliveries WHERE incident_id IN (SELECT id FROM incidents WHERE id=? OR telegram_card_owner_id=?) AND +status='sent' "
                "AND delivery_key NOT LIKE '%:calls-missed' AND (channel LIKE 'telegram.%' AND channel NOT LIKE '%.call') ORDER BY updated_at, rowid", (owner_id, owner_id),
            ).fetchall()
        card = None
        for row in rows:
            try:
                receipt = json.loads(row["result_json"] or "{}")
                message_id = receipt.get("message_id")
                chat_id = str(receipt.get("chat_id") or "")
                if type(message_id) is int and message_id > 0 and re.fullmatch(r"-?[0-9]+", chat_id):
                    if skip_private and self._is_operator_private_chat(chat_id):
                        continue
                    if receipt.get('card_deleted'):
                        card = None
                    elif card is None:
                        card = {"chat_id": chat_id, "message_id": message_id}
            except (ValueError, TypeError, AttributeError):
                continue
        return card

    def manual_ai_requested(self, incident_id: str) -> bool:
        with self._lock:
            return self._connection.execute("SELECT 1 FROM audit_events WHERE incident_id=? AND type='telegram_ai_requested' LIMIT 1", (incident_id,)).fetchone() is not None

    def latest_agent_session(self, incident_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute(
                "SELECT payload_json FROM events WHERE incident_id=? AND event_type IN "
                "('health.diagnosis_session_started','health.orchestrator_session_started','health.remediation_session_started') "
                "ORDER BY created_at DESC, rowid DESC LIMIT 1", (incident_id,),
            ).fetchone()
        return json.loads(row["payload_json"]) if row else None

    def latest_execution_identity(self, incident_id: str) -> dict[str, Any] | None:
        """Read only display metadata; leave native job/session ownership untouched."""
        with self._lock:
            row = self._connection.execute(
                "SELECT payload_json FROM events WHERE incident_id=? AND json_type(payload_json,'$.execution_identity')='object' "
                "ORDER BY created_at DESC,rowid DESC LIMIT 1", (incident_id,),
            ).fetchone()
        if not row:
            return None
        try:
            identity = json.loads(row["payload_json"])["execution_identity"]
            self._validate_execution_identity(identity)
        except (KeyError, ValueError, TypeError, ValidationError):
            return None  # Historical unvalidated metadata is not a native receipt.
        return dict(identity)

    def health_notification_decision(self, incident_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._connection.execute("SELECT payload_json FROM audit_events WHERE incident_id=? "
                "AND type='health_notification_decision' ORDER BY created_at DESC,rowid DESC LIMIT 1", (incident_id,)).fetchone()
        return json.loads(row['payload_json']) if row else None

    def health_notification_review_required(self, incident_id: str) -> bool:
        from .incident_card import setting
        if setting(self, 'telegram_all_notifications_enabled'):
            return False
        incident = self.get_incident(incident_id)
        if not incident or incident['severity'] in {'critical', 'emergency'} or self.manual_ai_requested(incident_id):
            return False
        # One replicated project policy owns this setting. An external watcher
        # already dispatches its own diagnosis; do not wait for a second AI job.
        if not self.get_health_diagnosis_policy(
                str(incident['project']),
                self._health_diagnosis_env_default(str(incident['project'])),
        )["enabled"]:
            return False
        with self._lock:
            return self._connection.execute("SELECT 1 FROM audit_events WHERE incident_id=? "
                "AND type='health_notification_waiting_ai' LIMIT 1", (incident_id,)).fetchone() is not None

    def record_telegram_ask(self, incident_id: str, actor: str, question: str) -> None:
        """Audit an operator question without treating its text as executable input."""
        normalized = question.strip()
        if not normalized or len(normalized) > 1000:
            raise ValidationError("ask question must be between 1 and 1000 characters")
        if self.get_incident(incident_id) is None:
            raise ValidationError("incident not found")
        with self._lock, self._connection:
            self._audit(incident_id, "telegram_ask_recorded", actor, {"question": normalized})

    def record_telegram_reply(self, chat_id: str, message_id: int, actor: str, text: str) -> dict[str, Any] | None:
        """Attach a native Telegram reply to the incident card it answers."""
        normalized = text.strip()
        if not normalized or len(normalized) > 1000 or message_id <= 0:
            raise ValidationError("reply must be between 1 and 1000 characters")
        with self._lock, self._connection:
            rows = self._connection.execute(
                "SELECT incident_id, result_json FROM deliveries WHERE (channel LIKE 'telegram.%' AND channel NOT LIKE '%.call') "
                "AND result_json IS NOT NULL ORDER BY updated_at DESC LIMIT 500"
            ).fetchall()
            for row in rows:
                try:
                    result = json.loads(str(row["result_json"]) or "{}")
                except (TypeError, ValueError):
                    continue
                if str(result.get("chat_id") or "") != str(chat_id) or result.get("message_id") != message_id:
                    continue
                incident_id = str(row["incident_id"])
                self._audit(
                    incident_id,
                    "telegram_reply_recorded",
                    actor,
                    {"reply_to_message_id": message_id, "text": normalized},
                )
                return self.get_incident(incident_id)
        return None

    def record_health_agent_progress(self, incident_id: str, delivery_id: str, payload: Mapping[str, Any], job: Mapping[str, Any]) -> list[dict[str, Any]]:
        """Persist useful progress snapshots observed while a remediation runs."""
        if job.get('route_id') in LOOP_ROUTES:
            with self._lock, self._connection:
                self._connection.execute("UPDATE deliveries SET result_json=? WHERE id=? AND incident_id=? AND status='sending'",
                                         (json.dumps(dict(job), ensure_ascii=False, sort_keys=True), delivery_id, incident_id))
        selection = payload.get("health_selection") if isinstance(payload.get("health_selection"), Mapping) else {}
        selected_plan = self._health_text(selection.get("plan_id") or "", 64)
        agent_session = job.get("agent_session") if isinstance(job.get("agent_session"), Mapping) else None
        if agent_session is not None:
            session_id = self._health_text(agent_session.get("session_id") or agent_session.get("sessionId") or "", 128)
            harness = self._health_text(agent_session.get("harness") or "", 32)
            stage = str(agent_session.get("profile") or ("health-remediation" if selected_plan else "health-diagnosis"))
            if session_id and harness:
                self.record_health_agent_session(
                    incident_id,
                    f"{incident_id}:{stage}_session:{harness}:{session_id}:v3",
                    selected_plan,
                    harness,
                    session_id,
                    "https://agent.bezrabotnyi.com",
                    stage=stage,
                    model=str(agent_session.get("model") or ""),
                )
        entries = job.get("progress")
        if not selected_plan or not isinstance(entries, list):
            return []
        recorded: list[dict[str, Any]] = []
        for entry in entries:
            if not isinstance(entry, Mapping) or entry.get("useful_progress") is not True:
                continue
            plan_id = self._health_text(entry.get("plan_id") or selected_plan, 64)
            if plan_id != selected_plan:
                continue
            step = self._health_text(entry.get("step") or "", 128)
            evidence_refs = [
                self._health_text(item, 128)
                for item in (entry.get("evidence_refs") if isinstance(entry.get("evidence_refs"), list) else [])[:16]
                if self._health_text(item, 128)
            ]
            fingerprint = self._health_text(entry.get("progress_fingerprint") or entry.get("fingerprint") or "", 128)
            if not (step or evidence_refs or fingerprint):
                continue
            if not fingerprint:
                fingerprint = hashlib.sha256(
                    json.dumps({"plan_id": plan_id, "step": step, "evidence_refs": evidence_refs}, sort_keys=True, separators=(",", ":")).encode()
                ).hexdigest()[:64]
            try:
                result = self.record_health_progress(
                    incident_id,
                    f"{delivery_id}:health.progress:{fingerprint}",
                    plan_id,
                    step,
                    evidence_refs,
                    fingerprint,
                    step.strip().lower() in {"heartbeat", "keepalive", "heartbeat-only"},
                    "agent-herder",
                )
            except ValidationError as error:
                with self._lock, self._connection:
                    self._audit(
                        incident_id,
                        "health.progress_rejected",
                        "worker",
                        {"delivery_id": delivery_id, "reason": self._health_text(error, 256)},
                    )
                continue
            recorded.append(result)
        return recorded

    def record_health_agent_session(
        self,
        incident_id: str,
        idempotency_key: str,
        plan_id: str,
        harness: str,
        session_id: str,
        public_base_url: str,
        actor: str = "agent-herder",
        stage: str = "health-remediation",
        model: str = "",
    ) -> dict[str, Any]:
        """Persist an accepted health-agent session and its durable progress link."""
        incident = self.get_incident(incident_id)
        if incident is None or (not str(incident.get("event_type") or "").startswith("health.") and not self.manual_ai_requested(incident_id)):
            raise ValidationError("health remediation session requires a health incident")
        safe_plan = self._health_text(plan_id, 64)
        safe_harness = self._health_text(harness, 64).lower()
        safe_session = self._health_text(session_id, 128)
        if stage not in {"health-diagnosis", "health-orchestrator", "health-remediation"}:
            raise ValidationError("health agent session stage is invalid")
        if not re.fullmatch(r"[a-z][a-z0-9._:@-]{0,63}", safe_harness) or not safe_session:
            raise ValidationError("health remediation session identity is invalid")
        if stage == "health-remediation":
            selected = self.latest_health_selection(incident_id) or {}
            known = (*HEALTH_PLAN_IDS, *self._health_plan_candidates(incident_id))
            if safe_plan not in known or str(selected.get("plan_id") or "") != safe_plan:
                raise ValidationError("health remediation session plan does not match the selected plan")
        elif safe_plan and self._health_plan_candidates(incident_id):
            # With a plan card present a plan id on the diagnosis stage would
            # look like a selection. A repair-first executor names the plan it
            # ran, and that is an observation, not a selection.
            raise ValidationError("diagnosis and orchestrator sessions do not select a repair plan")
        parsed = urllib.parse.urlsplit(public_base_url.strip().rstrip("/"))
        if parsed.scheme != "https" or not parsed.hostname or parsed.query or parsed.fragment:
            raise ValidationError("Agent Herder public URL must be HTTPS")
        base_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))
        session_key = urllib.parse.quote(f"{safe_harness}:{safe_session}", safe="")
        session_url = f"{base_url}/#/session/{session_key}"
        session = {"plan_id": safe_plan, "stage": stage, "harness": safe_harness, "session_id": safe_session,
                   "session_url": session_url, "model": self._health_text(model, 256)}
        result = self.record_health_update(
            incident_id,
            idempotency_key,
            stage.replace("health-", "health.") + "_session_started",
            session,
            actor=actor,
        )
        with self._lock, self._connection:
            target = {"health_session": session}
            if not result.get('idempotent'):
                self._connection.execute('UPDATE incidents SET native_projection_json=NULL,native_polled_at=NULL WHERE id=?', (incident_id,))
            card = self.manual_ai_card(incident_id)
            if card is not None:
                target["ai_card"] = card
            original_card = self.original_telegram_card(incident_id)
            if original_card is not None:
                target["incident_card"] = original_card
            delivery_id = self._schedule_delivery(
                incident_id,
                "telegram.main",
                f"{stage.replace('health-', 'health.')}_session:{safe_harness}:{safe_session}",
                time.time(),
                target,
            )
            # Older ACK handling cancelled these informational deliveries.
            self._connection.execute(
                "UPDATE deliveries SET status='queued', due_at=?, last_error=NULL, target_json=?, updated_at=? "
                "WHERE id=? AND status='cancelled'",
                (time.time(), json.dumps(target, ensure_ascii=False), time.time(), delivery_id),
            )
            if self.health_notification_review_required(incident_id) and original_card is None:
                self._connection.execute("UPDATE deliveries SET status='cancelled',last_error='notification awaiting AI decision/original card' WHERE id=?", (delivery_id,))
        return {**result, "session_url": session_url, "session_delivery_id": delivery_id}

    def _record_health_remediation_receipt(
        self,
        incident_id: str,
        delivery_id: str,
        receipt: Mapping[str, Any],
        health_context: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Turn one completed remediation receipt into durable health outcomes.

        The agent's terminal message is not itself a resolution claim.  The
        source fingerprint, a distinct verifier identity, useful progress, and
        the matching verification receipt are all required before resolving.
        Stable keys make a worker retry safe after a crash between any step.
        """
        agent_receipt = receipt.get("agent_receipt")
        if not isinstance(agent_receipt, Mapping):
            return {"accepted": False, "resolved": False, "reason": "agent remediation receipt is missing"}
        selection = health_context.get("selection") if isinstance(health_context.get("selection"), Mapping) else {}
        selected_plan = self._health_text(selection.get("plan_id") or "", 64)
        receipt_plan = self._health_text(agent_receipt.get("plan_id") or "", 64)
        if not selected_plan or not receipt_plan or selected_plan != receipt_plan:
            return {"accepted": False, "resolved": False, "reason": "remediation receipt plan does not match the selected plan"}

        def refs(value: Any) -> list[str]:
            if not isinstance(value, list):
                return []
            result: list[str] = []
            for item in value[:16]:
                bounded = self._health_text(item, 128)
                if bounded and bounded not in result:
                    result.append(bounded)
            return result

        trace_refs: list[str] = []
        for value in (health_context.get("trace_refs"), agent_receipt.get("trace_refs")):
            for trace_ref in refs(value):
                if trace_ref not in trace_refs:
                    trace_refs.append(trace_ref)
        for value in (receipt.get("job_id"), agent_receipt.get("session_id")):
            bounded = self._health_text(value, 128)
            if bounded and bounded not in trace_refs:
                trace_refs.append(bounded)

        evidence_refs = refs(agent_receipt.get("evidence_refs"))
        progress_fingerprint = self._health_text(agent_receipt.get("progress_fingerprint") or "", 128)
        if not progress_fingerprint:
            progress_fingerprint = hashlib.sha256(
                json.dumps({"plan_id": selected_plan, "step": agent_receipt.get("step") or selected_plan, "evidence_refs": evidence_refs}, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()[:64]
        progress_key = f"{delivery_id}:health.progress:{progress_fingerprint}"
        try:
            progress_step = self._health_text(agent_receipt.get("step") or selected_plan, 128)
            previous_progress = self.latest_health_progress(incident_id, selected_plan)
            if previous_progress is not None and all(
                previous_progress.get(field) == expected
                for field, expected in (
                    ("step", progress_step),
                    ("evidence_refs", evidence_refs),
                    ("progress_fingerprint", progress_fingerprint),
                )
            ):
                progress = {"idempotent": True, "payload": previous_progress}
            else:
                progress = self.record_health_progress(
                    incident_id,
                    progress_key,
                    selected_plan,
                    progress_step,
                    evidence_refs,
                    progress_fingerprint,
                    progress_step.strip().lower() in {"heartbeat", "keepalive", "heartbeat-only"},
                    "agent-herder",
                )
            observed_state = self._health_text(agent_receipt.get("observed_state") or "", 32)
            if observed_state == "unknown" and selected_plan == "observe":
                if not evidence_refs:
                    return {
                        "accepted": False,
                        "resolved": False,
                        "reason": "observation requires useful evidence",
                        "progress": progress,
                    }
                return {
                    "accepted": True,
                    "resolved": False,
                    "reason": "observation completed; source state remains unknown",
                    "progress": progress,
                }
            if observed_state == "degraded":
                outcome = {
                    "plan_id": selected_plan,
                    "observed_state": "degraded",
                    "step": progress_step,
                    "progress_fingerprint": progress_fingerprint,
                    "evidence_refs": evidence_refs,
                    "trace_refs": trace_refs[:16],
                }
                with self._lock, self._connection:
                    outcome_delivery_id = self._schedule_delivery(
                        incident_id,
                        "telegram.main",
                        f"health.remediation_degraded:{selected_plan}:{progress_fingerprint}",
                        time.time(),
                        {"health_outcome": outcome},
                    )
                return {
                    "accepted": True,
                    "resolved": False,
                    "reason": "selected remediation plan completed; source remains degraded",
                    "progress": progress,
                    "outcome_delivery_id": outcome_delivery_id,
                }
            verification = self._health_event_payload(incident_id, HEALTH_UPDATE_EVENT_TYPES["verification"])
            verification_actor = self._health_text(verification.get("actor") or "", 128) if isinstance(verification, Mapping) else ""
            if not isinstance(verification, Mapping) or not verification_actor:
                return {
                    "accepted": False,
                    "resolved": False,
                    "reason": "an independent health verification receipt is required before remediation can resolve",
                    "progress": progress,
                }
            if not self._health_verification_is_independent(verification):
                raise ValidationError("health verification must come from an independent actor")

            source_id = self._health_text(verification.get("source_id") or "", 128)
            expected_source_id = self._health_text(health_context.get("source_id") or "", 128)
            source_fingerprint = self._health_text(verification.get("fingerprint") or "", 128)
            expected_fingerprint = self._health_text(health_context.get("source_fingerprint") or "", 128)
            verifier_id = self._health_text(verification.get("verifier_id") or "", 128)
            verification_id = self._health_text(verification.get("verification_id") or "", 128)
            receipt_source_id = self._health_text(agent_receipt.get("source_id") or "", 128)
            receipt_fingerprint = self._health_text(agent_receipt.get("source_fingerprint") or agent_receipt.get("fingerprint") or "", 128)
            receipt_verification_id = self._health_text(agent_receipt.get("verification_id") or "", 128)
            receipt_verifier_id = self._health_text(agent_receipt.get("verifier_id") or agent_receipt.get("verification_source_id") or "", 128)
            if not source_id or not verifier_id or not verification_id or not bool(verification.get("healthy")):
                raise ValidationError("independent health verification receipt is incomplete or unhealthy")
            if receipt_source_id and receipt_source_id != source_id:
                raise ValidationError("remediation receipt source does not match the independent verification")
            if receipt_fingerprint and receipt_fingerprint != source_fingerprint:
                raise ValidationError("remediation receipt fingerprint does not match the independent verification")
            if receipt_verification_id and receipt_verification_id != verification_id:
                raise ValidationError("remediation receipt verification does not match the independent verification")
            if receipt_verifier_id and receipt_verifier_id != verifier_id:
                raise ValidationError("remediation receipt verifier does not match the independent verification")
            if expected_source_id and source_id != expected_source_id:
                raise ValidationError("health verification source must match the original source")
            if expected_fingerprint and source_fingerprint != expected_fingerprint:
                raise ValidationError("health verification fingerprint must match the original source")
            try:
                elapsed_ms = max(0, min(86_400_000, int(receipt.get("elapsed_ms") or 0)))
            except (TypeError, ValueError):
                elapsed_ms = 0
            resolved = self.resolve_health_incident(
                incident_id,
                source_id,
                verification_id,
                "agent-herder",
                elapsed_ms=elapsed_ms,
                trace_refs=trace_refs,
            )
            return {"accepted": True, "resolved": True, "progress": progress, "verification": verification, "resolved_incident": resolved}
        except ValidationError as error:
            return {"accepted": False, "resolved": False, "reason": self._health_text(error, 256), "progress": locals().get("progress")}

    def _record_health_repair_first_receipt(
        self,
        incident_id: str,
        delivery_id: str,
        receipt: Mapping[str, Any],
        health_context: Mapping[str, Any],
    ) -> dict[str, Any]:
        """Record what a repair-first executor observed, without resolving.

        The executor is the actor that repaired, never the actor that verifies.
        Its claim keeps the original source identity and fingerprint so the
        independent producer can check exactly that source, but it can never
        close the incident on its own.
        """
        agent_receipt = receipt.get("agent_receipt")
        if not isinstance(agent_receipt, Mapping):
            return {"accepted": False, "resolved": False, "reason": "agent repair-first receipt is missing"}
        if agent_receipt.get("awaiting_human") is True:
            return {
                "accepted": True, "resolved": False, "awaiting_human": True,
                "question_ref": self._health_text(agent_receipt.get("question_ref") or "", 128),
                "reason": "one operator answer is pending in the bound session",
            }
        if agent_receipt.get("observer_only") is True and not agent_receipt.get("step"):
            return {"accepted": True, "resolved": False,
                    # A session handle/observer exit is never the business result.
                    # Native lifecycle/source verification still owns the outcome.
                    "awaiting_executor": True,
                    "observer_only": True}

        def refs(value: Any) -> list[str]:
            if not isinstance(value, list):
                return []
            result: list[str] = []
            for item in value[:16]:
                bounded = self._health_text(item, 128)
                if bounded and bounded not in result:
                    result.append(bounded)
            return result

        step = self._health_text(agent_receipt.get("step") or "", 128)
        observed_state = self._health_text(agent_receipt.get("observed_state") or "", 32)
        if not step or observed_state not in {"healthy", "degraded", "unknown"}:
            return {"accepted": False, "resolved": False, "reason": "repair-first receipt requires a step and a bounded observed_state"}
        plan_id = self._health_text(agent_receipt.get("plan_id") or "repair", 64)
        evidence_refs = refs(agent_receipt.get("evidence_refs"))
        source_id = self._health_text(agent_receipt.get("source_id") or "", 128)
        source_fingerprint = self._health_text(agent_receipt.get("source_fingerprint") or "", 128)
        progress_fingerprint = self._health_text(agent_receipt.get("progress_fingerprint") or "", 128)
        if not progress_fingerprint:
            progress_fingerprint = hashlib.sha256(
                json.dumps({"plan_id": plan_id, "step": step, "evidence_refs": evidence_refs}, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest()[:64]
        try:
            previous_progress = self.latest_health_progress(incident_id, plan_id)
            if previous_progress is not None and all(
                previous_progress.get(field) == expected
                for field, expected in (
                    ("step", step),
                    ("evidence_refs", evidence_refs),
                    ("progress_fingerprint", progress_fingerprint),
                )
            ):
                progress = {"idempotent": True, "payload": previous_progress}
            else:
                progress = self.record_health_progress(
                    incident_id,
                    f"{delivery_id}:health.progress:{progress_fingerprint}",
                    plan_id, step, evidence_refs, progress_fingerprint,
                    step.strip().lower() in {"heartbeat", "keepalive", "heartbeat-only"},
                    "agent-herder",
                )
        except ValidationError as error:
            return {"accepted": False, "resolved": False, "reason": self._health_text(error, 256)}
        outcome: dict[str, Any] = {
            "accepted": True, "resolved": False, "progress": progress,
            "observed_state": observed_state,
            "source_id": source_id, "source_fingerprint": source_fingerprint,
            "awaiting_verification": observed_state == "healthy",
        }
        if observed_state == "healthy":
            outcome["reason"] = "executor observation recorded; an independent producer verification must close this incident"
            outcome["verification_required"] = {
                "source_id": source_id, "source_fingerprint": source_fingerprint, "plan_id": plan_id,
            }
        else:
            outcome["outcome_delivery_id"] = self.schedule_health_outcome(
                incident_id, observed_state, f"repair-first:{progress_fingerprint}"
            )
        return outcome

    def _resolve_after_independent_verification(self, incident_id: str, verification: Mapping[str, Any]) -> dict[str, Any] | None:
        """Resolve a repair-first incident once an independent producer verified it.

        The executor only observed; this is the first point where the original
        source can actually be closed, and it reuses the unchanged fail-closed
        resolution gate.
        """
        if self._health_selected_plan(incident_id) is not None:
            return None
        payload = verification.get("payload") if isinstance(verification.get("payload"), Mapping) else verification
        plan_ids = [
            str(self._health_text(event.get("payload", {}).get("plan_id") or "", 64))
            for event in self._health_events(incident_id, HEALTH_UPDATE_EVENT_TYPES["progress"])
        ]
        plan_id = next((value for value in plan_ids if value in _HEALTH_REPAIR_FIRST_PLAN_IDS), "")
        if not plan_id or not self._health_useful_progress_exists(incident_id, plan_id):
            return None
        if not self._health_verification_is_independent(payload):
            return None
        source_id = self._health_text(payload.get("source_id") or "", 128)
        verification_id = self._health_text(payload.get("verification_id") or "", 128)
        if not source_id or not verification_id or not bool(payload.get("healthy")):
            return None
        if not self._healthy_verification_matches(incident_id):
            return None
        if self.get_incident(incident_id)["state"] == "resolved":
            return {"resolved": True, "idempotent": True}
        resolved = self.resolve_health_incident(
            incident_id, source_id, verification_id, "producer:verification",
            elapsed_ms=0, executor_plan_id=plan_id,
        )
        return {"resolved": True, "resolved_incident": resolved}

    def record_agent_job_result(self, incident_id: str, delivery_id: str, job_name: str, receipt: Mapping[str, Any], health_context: Mapping[str, Any] | None = None) -> dict[str, Any]:
        """Persist a bounded terminal agent-job receipt without raw command output."""
        if self.get_incident(incident_id) is None:
            raise ValidationError("incident not found")
        result = receipt.get("agent_receipt") if isinstance(receipt.get("agent_receipt"), Mapping) else {}
        classification = result.get('classification')
        if isinstance(classification, Mapping) and classification.get('class') in {'log','repair','important','emergency'}:
            # Classification is audit context, never a source-health verdict,
            # native action grant or independent right to contact the operator.
            with self._lock, self._connection:
                previous = self._connection.execute("SELECT 1 FROM audit_events WHERE incident_id=? AND type='incident_classification' AND json_extract(payload_json,'$.delivery_id')=? LIMIT 1", (incident_id,delivery_id)).fetchone()
                if previous is None:
                    self._audit(incident_id,'incident_classification','classifier',
                                {'delivery_id':delivery_id,**{key:self._health_text(classification.get(key),400)
                                    for key in ('class','confidence','reason','status','model','elapsed_ms')}})
        pending_observer = (
            receipt.get("status") == "completed" and result.get("path") == "repair-first"
            and result.get("observer_only") is True and result.get("awaiting_human") is not True
            and not result.get("receipt_rejected")
            and bool(str(result.get("session_id") or result.get("sessionId") or "").strip())
            and bool(str(result.get("harness") or "").strip())
            and type(result.get("notify_user")) is not bool
        )
        if job_name == HEALTH_DIAGNOSIS_AGENT_JOB and self.health_notification_review_required(incident_id) and not pending_observer:
            # Only a real boolean false suppresses delivery. Missing/invalid
            # judgement fails open for operator review, never hides a failure.
            decision = {"notify_user": result.get("notify_user") is not False,
                        "reason": self._health_text(result.get("notification_reason") or "Диагностика не дала решения об уведомлении.", 500)}
            with self._lock, self._connection:
                self._audit(incident_id, 'health_notification_decision', 'worker', decision)
                current = self.get_incident(incident_id)
                if decision['notify_user'] and current['state'] != 'resolved' and not current.get('notifications_muted'):
                    self._schedule_consumer_policy(incident_id, str(current['consumer_id']), time.time())
        context = health_context if isinstance(health_context, Mapping) else {}
        try:
            elapsed_ms = max(0, min(86_400_000, int(receipt.get("elapsed_ms") or 0)))
        except (TypeError, ValueError):
            elapsed_ms = 0
        summary = {
            "delivery_id": self._health_text(delivery_id, 128),
            "agent_job": self._health_text(job_name, 128),
            "hub_job_id": self._health_text(receipt.get("job_id") or "", 128),
            "route_id": self._health_text(receipt.get("route_id") or "", 128),
            "status": self._health_text(receipt.get("status") or "", 32),
            "session_id": self._health_text(result.get("session_id") or result.get("sessionId") or "", 128),
            "harness": self._health_text(result.get("harness") or "", 32),
            "model": self._health_text(result.get("model") or "", 128),
            "created": result.get("created") is True,
            "delivery": self._health_text(result.get("delivery") or "", 32),
            "elapsed_ms": elapsed_ms,
            "correlation_id": self._health_text(context.get("correlation_id") or result.get("correlation_id") or "", 128),
            "trace_refs": [self._health_text(item, 128) for item in (context.get("trace_refs") if isinstance(context.get("trace_refs"), list) else result.get("trace_refs", []))[:16]],
            "evidence_refs": [self._health_text(item, 128) for item in (result.get("evidence_refs") if isinstance(result.get("evidence_refs"), list) else [])[:16]],
            "source_id": self._health_text(result.get("source_id") or "", 128),
            "source_fingerprint": self._health_text(result.get("source_fingerprint") or "", 128),
            "verifier_id": self._health_text(result.get("verifier_id") or "", 128),
            "verification_id": self._health_text(result.get("verification_id") or "", 128),
            "observed_state": self._health_text(result.get("observed_state") or "", 32),
        }
        selection = context.get("selection") if isinstance(context.get("selection"), Mapping) else {}
        execution = selection.get("execution") if isinstance(selection, Mapping) else {}
        if isinstance(selection, Mapping):
            summary["plan_id"] = self._health_text(selection.get("plan_id") or result.get("plan_id") or "", 64)
        if isinstance(execution, Mapping):
            summary["harness"] = self._health_text(result.get("harness") or execution.get("runtime") or "", 32)
            summary["model"] = self._health_text(execution.get("model") or result.get("model") or "", 128)
            summary["reasoning"] = self._health_text(execution.get("reasoning") or result.get("reasoning") or "", 16)
            summary["topic"] = self._health_text(execution.get("topic") or result.get("topic") or "", 64)
        with self._lock, self._connection:
            event_type = "agent_job_failed" if summary["status"] == "failed" else "agent_job_completed"
            self._audit(incident_id, event_type, "worker", summary)
            if job_name == HEALTH_DIAGNOSIS_AGENT_JOB and self._explicit_agent_prelaunch_negative(receipt, incident_id):
                delivery = self._connection.execute('SELECT incident_id,channel,result_json FROM deliveries WHERE id=?',(delivery_id,)).fetchone()
                if (delivery and delivery['incident_id'] == incident_id
                        and delivery['channel'] == 'gptadmin.agent:' + HEALTH_DIAGNOSIS_AGENT_JOB
                        and delivery['result_json'] is None):
                    negative = {key:result[key] for key in ('status','source','reason','admission','operation_id','incident_id','human_held','retryable','non_retryable')}
                    proof = dict(schema='notify.agent-prelaunch.v1',delivery_id=delivery_id,
                                 incident_id=incident_id,agent_job=job_name,status='completed',
                                 job_id=receipt['job_id'],route_id=receipt['route_id'],agent_receipt=negative)
                    self._connection.execute('UPDATE deliveries SET result_json=? WHERE id=? AND result_json IS NULL',
                        (json.dumps(proof,sort_keys=True),delivery_id))
                    self._audit(incident_id,'agent_job_prelaunch_not_attempted','worker',proof)
        if job_name in {"health-diagnosis", HEALTH_REMEDIATION_AGENT_JOB} and summary.get("session_id") and summary.get("harness"):
            # The run-time session callback already posted this durable link
            # with the receipt's full model route (e.g. "provider/model") and
            # actor="agent-herder". Replay the exact same payload so the
            # idempotent branch returns the existing event instead of raising
            # IdempotencyConflict (which marked every completed remediation
            # job failed and retried the whole session forever).
            self.record_health_agent_session(
                incident_id,
                f"{incident_id}:{job_name}_session:{summary['harness']}:{summary['session_id']}:v3",
                str(summary["plan_id"]),
                str(summary.get("harness") or "zcode"),
                str(summary["session_id"]),
                "https://agent.bezrabotnyi.com",
                actor="agent-herder",
                stage=job_name,
                model=self._health_text(result.get("model") or summary.get("model") or "", 256),
            )
        if job_name == HEALTH_DIAGNOSIS_AGENT_JOB and str(result.get("path") or "") == "repair-first" and summary["status"] == "completed":
            # One executor session repaired the consumer itself; its outcome
            # still has to pass the independent-verification gate.
            repair_first_result = self._record_health_repair_first_receipt(incident_id, delivery_id, receipt, context)
            if not repair_first_result.get("accepted") and not repair_first_result.get("awaiting_human"):
                with self._lock, self._connection:
                    self._audit(
                        incident_id,
                        "health.repair_first_receipt_rejected",
                        "worker",
                        {"delivery_id": delivery_id, "reason": self._health_text(repair_first_result.get("reason") or "unknown", 256)},
                    )
            if not repair_first_result.get("resolved") and not repair_first_result.get("outcome_delivery_id") and not repair_first_result.get("awaiting_human") and not repair_first_result.get("awaiting_executor"):
                self.schedule_health_outcome(incident_id, "unknown", f"repair-first:{delivery_id}")
            return {**repair_first_result, "health_workflow": True, "repair_first": True}
        if job_name == HEALTH_REMEDIATION_AGENT_JOB and summary["status"] == "completed" and isinstance(health_context, Mapping):
            workflow_result = self._record_health_remediation_receipt(incident_id, delivery_id, receipt, health_context)
            if not workflow_result.get("accepted"):
                with self._lock, self._connection:
                    self._audit(
                        incident_id,
                        "health.remediation_receipt_rejected",
                        "worker",
                        {"delivery_id": delivery_id, "reason": self._health_text(workflow_result.get("reason") or "unknown", 256)},
                    )
            if not workflow_result.get("resolved") and not workflow_result.get("outcome_delivery_id"):
                self.schedule_health_outcome(incident_id, "unknown", f"agent-result:{delivery_id}")
            return workflow_result
        if job_name in {"health-diagnosis", HEALTH_REMEDIATION_AGENT_JOB}:
            if summary["status"] == "failed":
                self.schedule_health_outcome(incident_id, "failed", f"agent-result:{delivery_id}")
            elif summary["status"] == "completed":
                if str(result.get("path") or "") == "repair-first":
                    # The executor already published its own verified outcome;
                    # scheduling a second "plans_ready" card here would undo
                    # the repair-first contract.
                    return {"accepted": True, "resolved": False, "health_workflow": True, "repair_first": True}
                status = "plans_ready" if job_name == "health-diagnosis" and self.latest_health_plans(incident_id) else "unknown"
                self.schedule_health_outcome(incident_id, status, f"agent-result:{delivery_id}")
        return {"accepted": True, "resolved": False, "health_workflow": False}

    def schedule_health_outcome(self, incident_id: str, status: str, key: str) -> str | None:
        """Queue one informational conclusion; never imply recovery from a session handle."""
        with self._lock, self._connection:
            incident = self.get_incident(incident_id)
            original = self._health_original_event(incident_id)
            # Manual AI is also available on ordinary incidents. Its terminal
            # or uncertain launch outcome must replace the selected card even
            # when the producer did not send a typed health event.
            manual_ai = self.manual_ai_requested(incident_id)
            manual_outcome = manual_ai and (
                status in {"failed", "interrupted", "human_stopped", "source_blocked"}
                or (status == "unknown" and not self.latest_agent_session(incident_id))
            )
            if incident is None or (original is None and not manual_outcome):
                return None
            if self.health_notification_review_required(incident_id) and self.original_telegram_card(incident_id) is None:
                if status in {'failed', 'unknown', 'interrupted'} and not self.health_notification_decision(incident_id):
                    self._audit(incident_id, 'health_notification_decision', 'worker',
                        {'notify_user': True, 'reason': 'Диагностика не завершилась. Нужна проверка причины.'})
                    if incident['state'] != 'resolved' and not incident.get('notifications_muted'):
                        self._schedule_consumer_policy(incident_id, str(incident['consumer_id']), time.time())
                return None
            original = original or {}
            if str(original.get("correlation_id") or "").startswith("corr:live-health-canary:"):
                return None
            if incident["state"] == "resolved" and status not in {"resolved", "recovered", 'phase_changed'}:
                return None
            outcome: dict[str, Any] = {"status": status}
            row = self._connection.execute(
                "SELECT target_json FROM deliveries WHERE incident_id = ? AND channel = 'telegram.main' "
                "AND json_type(target_json, '$.health_session') = 'object' ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (incident_id,),
            ).fetchone()
            if row is not None:
                outcome["session_url"] = json.loads(row["target_json"])["health_session"].get("session_url", "")
            step = "health.resolved" if status == "resolved" else f"health.outcome:{key}"
            target = {"health_outcome": outcome}
            card = self.original_telegram_card(incident_id)
            if card is None and manual_ai:
                card = self.manual_ai_card(incident_id)
            if card is not None:
                target["incident_card"] = card
            return self._schedule_delivery(incident_id, "telegram.main", step, time.time(), target)

    @staticmethod
    def _health_text(value: Any, limit: int = 256) -> str:
        from .health_workflow import sanitize_bounded_text

        return sanitize_bounded_text(value, limit)

    @classmethod
    def _health_execution(cls, value: Any) -> dict[str, str]:
        """Return only the canonical, bounded remediation execution profile."""
        from .health_workflow import bounded_health_execution

        try:
            execution = bounded_health_execution(value)
        except ValidationError:
            return {}
        return {key: cls._health_text(item, 64) for key, item in execution.items()}

    @classmethod
    def _health_value(cls, value: Any, depth: int = 0) -> Any:
        if depth >= 4:
            return "[truncated]"
        if isinstance(value, Mapping):
            return {str(key): cls._health_value(nested, depth + 1) for key, nested in value.items() if not any(term in str(key).lower() for term in ("secret", "token", "password", "credential", "authorization"))}
        if isinstance(value, list):
            return [cls._health_value(item, depth + 1) for item in value[:10]]
        if isinstance(value, str):
            return cls._health_text(value, 256)
        if isinstance(value, (int, float, bool)) or value is None:
            return value
        return cls._health_text(value, 256)

    @classmethod
    def _health_payload(cls, payload: Mapping[str, Any]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in payload.items():
            safe_key = str(key)
            if safe_key == "execution":
                result[safe_key] = cls._health_execution(value)
            elif safe_key == "plans" and isinstance(value, list):
                result[safe_key] = [
                    {
                        "plan_id": cls._health_text(item.get("plan_id") or item.get("id") or "", 64),
                        "title": cls._health_text(item.get("title") or "", 128),
                        "summary": cls._health_text(item.get("summary") or item.get("body") or "", 256),
                        "step": cls._health_text(item.get("step") or "", 64),
                        "off_watch": item.get("off_watch") is True,
                        "execution": cls._health_execution(item.get("execution")),
                    }
                    for item in value[:3]
                    if isinstance(item, Mapping)
                ]
            else:
                result[safe_key] = cls._health_value(value)
        return result

    def _health_event_row(self, incident_id: str, event_type: str) -> sqlite3.Row | None:
        return self._connection.execute(
            "SELECT * FROM events WHERE incident_id = ? AND event_type = ? ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (incident_id, event_type),
        ).fetchone()

    def _health_event_payload(self, incident_id: str, event_type: str) -> dict[str, Any] | None:
        row = self._health_event_row(incident_id, event_type)
        if row is None:
            return None
        try:
            payload = json.loads(str(row["payload_json"]))
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, dict) else None

    def _health_original_event(self, incident_id: str) -> dict[str, Any] | None:
        incident = self.get_incident(incident_id)
        if incident is None:
            return None
        if not str(incident.get("event_type") or "").startswith("health."):
            return None
        row = self._connection.execute(
            "SELECT payload_json FROM events WHERE incident_id = ? ORDER BY created_at ASC, rowid ASC LIMIT 1",
            (incident_id,),
        ).fetchone()
        if row is None:
            return None
        try:
            payload = json.loads(str(row["payload_json"]))
        except json.JSONDecodeError:
            return None
        return payload if isinstance(payload, dict) else None

    def _health_source_sessions(self, incident_id: str) -> list[dict[str, str]]:
        """Use persisted native receipts, never infer ancestry from names or status."""
        from .source_gate import source_chain
        rows = self._connection.execute(
            "SELECT payload_json FROM events WHERE rowid IN ("
            "SELECT MAX(rowid) FROM events WHERE incident_id = ? AND event_type IN "
            "('health.diagnosis_session_started','health.orchestrator_session_started','health.remediation_session_started') "
            "GROUP BY json_extract(payload_json, '$.harness'), json_extract(payload_json, '$.session_id')) "
            "ORDER BY rowid DESC LIMIT 33", (incident_id,),
        ).fetchall()
        sources = [{"harness": data.get("harness"), "sessionId": data.get("session_id")} for row in rows if isinstance(data := json.loads(row["payload_json"]), dict)]
        # Older receipts stored native identities with the accepted plan batch.
        plans = self.latest_health_event(incident_id, "health.plans_attached")
        orchestration = plans["payload"].get("orchestration") if plans else None
        legacy: list[dict[str, str]] = []
        if isinstance(orchestration, Mapping):
            for role in ("orchestrator", "diagnosis"):
                native_id = orchestration.get(f"{role}_session_id")
                if native_id:
                    legacy.append({"harness": orchestration.get(f"{role}_harness") or orchestration.get("harness"), "sessionId": native_id})
        return source_chain(sources, legacy)

    def health_incident_is_synthetic(self, incident_id: str) -> bool:
        """Classify synthetic health incidents from their persisted source event."""
        original = self._health_original_event(incident_id)
        return isinstance(original, Mapping) and str(original.get("correlation_id") or "").startswith(_SYNTHETIC_HEALTH_CORRELATION_PREFIX)

    def latest_health_agent_session(self, incident_id: str) -> dict[str, str] | None:
        """Latest persisted agent session for an incident, preferring the repair stage."""
        stage_rank = {
            "health.remediation_session_started": 0,
            "health.orchestrator_session_started": 1,
            "health.diagnosis_session_started": 2,
        }
        with self._lock:
            rows = self._connection.execute(
                "SELECT event_type, payload_json FROM events WHERE incident_id = ? AND event_type IN "
                "('health.diagnosis_session_started','health.orchestrator_session_started','health.remediation_session_started') "
                "ORDER BY created_at DESC, rowid DESC LIMIT 9",
                (incident_id,),
            ).fetchall()
        best: tuple[tuple[int, int], dict[str, str]] | None = None
        newest_rank: dict[str, int] = {}
        for row in rows:
            try:
                data = json.loads(str(row["payload_json"]))
            except (TypeError, ValueError):
                continue
            if not isinstance(data, dict):
                continue
            harness = self._health_text(data.get("harness") or "", 32)
            session_id = self._health_text(data.get("session_id") or "", 128)
            if not harness or not session_id:
                continue
            stage = str(row["event_type"])
            newest_rank.setdefault(stage, len(newest_rank))
            candidate = {"harness": harness, "session_id": session_id, "stage": stage.replace("_session_started", ""),
                         "session_url": self._health_text(data.get("session_url") or "", 512)}
            rank = (stage_rank.get(stage, 9), newest_rank[stage])
            if best is None or rank < best[0]:
                best = (rank, candidate)
        return best[1] if best else None

    def _health_plan_candidates(self, incident_id: str) -> list[str]:
        attached = self._health_event_payload(incident_id, HEALTH_UPDATE_EVENT_TYPES["plans"])
        if attached is not None:
            plans = attached.get("plans")
            if isinstance(plans, list):
                result: list[str] = []
                for plan in plans:
                    if isinstance(plan, Mapping):
                        candidate = str(plan.get("plan_id") or plan.get("id") or "").strip()
                        if candidate:
                            result.append(candidate)
                if result:
                    return result
        # Plans are a post-diagnosis artifact.  Never let a caller select one
        # of the old generic defaults before OmniRoute attached the diagnosis.
        return []

    def _health_plan_details(self, incident_id: str, plan_id: str) -> dict[str, Any]:
        attached = self._health_event_payload(incident_id, HEALTH_UPDATE_EVENT_TYPES["plans"])
        plans = attached.get("plans") if isinstance(attached, Mapping) else None
        if isinstance(plans, list):
            for plan in plans:
                if isinstance(plan, Mapping) and str(plan.get("plan_id") or plan.get("id") or "").strip() == plan_id:
                    return {
                        "plan_id": plan_id,
                        "execution": self._health_execution(plan.get("execution")),
                    }
        raise ValidationError("unknown health plan")

    def _health_remediation_delivery_id(self, incident_id: str, plan_id: str) -> str | None:
        row = self._connection.execute(
            "SELECT id FROM deliveries WHERE delivery_key = ?",
            (f"{incident_id}:gptadmin.agent:{HEALTH_REMEDIATION_AGENT_JOB}:plan:{plan_id}",),
        ).fetchone()
        return str(row["id"]) if row is not None else None

    def _health_selected_plan(self, incident_id: str) -> str | None:
        payload = self._health_event_payload(incident_id, HEALTH_UPDATE_EVENT_TYPES["plan_selection"])
        if payload is None:
            return None
        plan_id = str(payload.get("plan_id") or "").strip()
        return plan_id or None

    def latest_health_progress(self, incident_id: str, plan_id: str) -> dict[str, Any] | None:
        """Return the latest health progress receipt for one plan."""
        with self._lock:
            rows = self._connection.execute(
                "SELECT payload_json FROM events WHERE incident_id = ? AND event_type = ? ORDER BY created_at DESC, rowid DESC",
                (incident_id, HEALTH_UPDATE_EVENT_TYPES["progress"]),
            ).fetchall()
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"]))
            except json.JSONDecodeError:
                continue
            if isinstance(payload, dict) and str(payload.get("plan_id") or "").strip() == plan_id:
                return payload
        return None

    def _health_progress_useful(self, incident_id: str, plan_id: str, step: str, evidence_refs: list[str], progress_fingerprint: str) -> bool:
        previous = self.latest_health_progress(incident_id, plan_id)
        if previous is None:
            return True
        return any(previous.get(field) != value for field, value in (("step", step), ("evidence_refs", evidence_refs), ("progress_fingerprint", progress_fingerprint))
        )

    def _record_health_event(
        self,
        incident_id: str,
        idempotency_key: str,
        event_type: str,
        payload: Mapping[str, Any],
        actor: str,
        *,
        useful: bool | None = None,
    ) -> dict[str, Any]:
        if not idempotency_key.strip():
            raise ValidationError("Idempotency-Key is required")
        incident = self.get_incident(incident_id)
        if incident is None:
            raise ValidationError("incident not found")
        now = time.time()
        safe_payload = self._health_payload(payload)
        payload_json = json.dumps(safe_payload, ensure_ascii=False, sort_keys=True)
        with self._lock, self._connection:
            self._begin_receipt_writer_snapshot()
            self._reject_bound_progress_key(idempotency_key)
            previous = self._connection.execute(
                "SELECT event_id, payload_json FROM events WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if previous is not None:
                if previous["payload_json"] != payload_json:
                    raise IdempotencyConflict("Idempotency-Key was already used with different event content")
                previous_payload = self._health_payload(json.loads(str(previous["payload_json"])) if str(previous["payload_json"]) else {})
                return {"event_id": previous["event_id"], "incident_id": incident_id, "idempotent": True, "useful": bool(previous_payload.get("useful")) if isinstance(previous_payload, dict) else False, "payload": previous_payload}
            return self._insert_health_event_locked(
                incident_id, idempotency_key, event_type, safe_payload, payload_json, actor, now, useful,
            )

    def _begin_receipt_writer_snapshot(self):
        # Mesh owns a writer transaction on context entry. SQLite begins
        # lazily (on its first write), too late for admission/readback checks.
        if isinstance(self._connection, sqlite3.Connection) and not self._connection.in_transaction:
            self._connection.execute("BEGIN IMMEDIATE")

    @contextmanager
    def _create_event_writer_context(self):
        # Recheck ownership after re-acquiring the lock. Never let a sqlite
        # context manager commit or roll back someone else's transaction.
        if isinstance(self._connection, sqlite3.Connection) and self._connection.in_transaction:
            raise sqlite3.OperationalError("new event requires its own writer transaction")
        with self._connection:
            self._begin_receipt_writer_snapshot()
            yield

    @contextmanager
    def _receipt_lookup_snapshot(self):
        """One lookup snapshot, without committing a caller-owned SQLite transaction."""
        connection = self._connection
        if isinstance(connection, sqlite3.Connection):
            if connection.in_transaction:
                yield
            else:
                with connection:
                    connection.execute("BEGIN")
                    yield
        else:
            with connection:
                yield

    def _reject_bound_progress_key(self, key: str) -> None:
        if progress_receipts.bound_key_exists(self._connection, key):
            raise IdempotencyConflict("Idempotency-Key belongs to a bound progress receipt")

    def _insert_health_event_locked(
        self, incident_id, idempotency_key, event_type, safe_payload, payload_json,
        actor, now, useful, receipt_binding=None,
    ):
        """Insert exactly once inside the caller-owned writer transaction."""
        state = self._connection.execute('SELECT state FROM incidents WHERE id=?', (incident_id,)).fetchone()
        if state and state['state'] == 'discarded':
            raise ValidationError('discarded incident is terminal')
        event_id = f"evt_{uuid.uuid4().hex}"
        event_type_value = event_type[:128]
        self._connection.execute(
            "INSERT INTO events(idempotency_key, event_id, incident_id, payload_json, created_at, event_type, producer, plugin, correlation_id, parent_event_id, parent_incident_id, peer_ip, source_ip, proxy_ip, forwarded_for) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (idempotency_key, event_id, incident_id, payload_json, now, event_type_value, safe_payload.get("producer"), safe_payload.get("plugin"), safe_payload.get("correlation_id"), safe_payload.get("parent_event_id"), safe_payload.get("parent_incident_id"), safe_payload.get("peer_ip"), safe_payload.get("source_ip"), safe_payload.get("proxy_ip"), safe_payload.get("forwarded_for")),
        )
        if receipt_binding is not None:
            # Hash the original exact bounded structured event bytes (the
            # same meaning as legacy prose-compaction's original-content hash).
            self._connection.execute(
                "UPDATE events SET payload_sha256=? WHERE idempotency_key=? AND event_id=?",
                (hashlib.sha256(payload_json.encode()).hexdigest(), idempotency_key, event_id),
            )
            progress_receipts.insert(self._connection, idempotency_key, event_id, receipt_binding)
        audit_payload = dict(safe_payload)
        if useful is not None:
            audit_payload["useful"] = useful
        self._audit(incident_id, event_type_value, actor, audit_payload)
        result = {"event_id": event_id, "incident_id": incident_id, "idempotent": False, "payload": safe_payload}
        if useful is not None:
            result["useful"] = useful
        return result

    def record_health_update(self, incident_id: str, idempotency_key: str, event_type: str, payload: Mapping[str, Any], actor: str = "worker") -> dict[str, Any]:
        """Persist a bounded health update in the existing event and audit tables."""
        return self._record_health_event(incident_id, idempotency_key, event_type, payload, actor, useful=payload.get("useful_progress") if isinstance(payload, Mapping) else None)

    def record_health_plan_selection(self, incident_id: str, plan_id: str, actor: str, idempotency_key: str, *, trusted: bool = False) -> dict[str, Any]:
        """Persist one choice and queue one bounded remediation request."""
        with self._lock:
            safe_plan = self._health_text(plan_id, 64)
            if safe_plan not in self._health_plan_candidates(incident_id):
                raise ValidationError("unknown health plan")
            plan_details = self._health_plan_details(incident_id, safe_plan)
            selected = self._health_selected_plan(incident_id)
            if selected is not None:
                if selected != safe_plan:
                    raise ValidationError("health plan already selected")
                payload = self._health_event_payload(incident_id, HEALTH_UPDATE_EVENT_TYPES["plan_selection"]) or {"plan_id": safe_plan}
                return {
                    "event_id": None,
                    "incident_id": incident_id,
                    "idempotent": True,
                    "plan_id": safe_plan,
                    "useful": False,
                    "payload": payload,
                    "remediation_delivery_id": self._health_remediation_delivery_id(incident_id, safe_plan),
                }
            try:
                # The process lock is not enough when two HTTP workers have
                # separate NotificationCenter instances.  The primary key is
                # the durable single-winner gate across those processes.
                with self._connection:
                    selection = self._connection.execute(
                        "INSERT INTO health_plan_selections(incident_id, plan_id, idempotency_key, created_at) "
                        "SELECT id, ?, ?, ? FROM incidents WHERE id=? AND state NOT IN ('resolved','discarded','closed_silent')",
                        (safe_plan, idempotency_key, time.time(), incident_id),
                    )
                    if selection.rowcount != 1:
                        raise ValidationError("health plan selection requires an active incident")
                    result = self._record_health_event(
                        incident_id,
                        idempotency_key,
                        HEALTH_UPDATE_EVENT_TYPES["plan_selection"],
                        {"plan_id": safe_plan, "actor": actor,
                         "trusted_source": "telegram_button" if trusted else None,
                         "execution": plan_details["execution"]},
                        actor,
                        useful=True,
                    )
                    remediation = self._record_health_event(
                        incident_id,
                        f"{idempotency_key}:remediation",
                        HEALTH_UPDATE_EVENT_TYPES["remediation"],
                        {
                            "plan_id": safe_plan,
                            "actor": actor,
                            "agent_job": HEALTH_REMEDIATION_AGENT_JOB,
                            "execution": plan_details["execution"],
                        },
                        actor,
                        useful=True,
                    )
                    remediation_delivery_id = self._schedule_delivery(
                        incident_id,
                        f"gptadmin.agent:{HEALTH_REMEDIATION_AGENT_JOB}",
                        f"plan:{safe_plan}",
                        time.time(),
                        self._health_agent_delivery_target(),
                    )
                    self._connection.execute(
                        "UPDATE health_plan_selections SET event_id = ? WHERE incident_id = ?",
                        (result.get("event_id"), incident_id),
                    )
            except sqlite3.IntegrityError as error:
                winner = self._connection.execute(
                    "SELECT plan_id FROM health_plan_selections WHERE incident_id = ?",
                    (incident_id,),
                ).fetchone()
                winning_plan = str(winner["plan_id"] if winner is not None else "")
                if winning_plan == safe_plan:
                    payload = self._health_event_payload(incident_id, HEALTH_UPDATE_EVENT_TYPES["plan_selection"]) or {"plan_id": safe_plan}
                    return {
                        "event_id": None,
                        "incident_id": incident_id,
                        "idempotent": True,
                        "plan_id": safe_plan,
                        "useful": False,
                        "payload": payload,
                        "remediation_delivery_id": self._health_remediation_delivery_id(incident_id, safe_plan),
                    }
                raise ValidationError("health plan already selected") from error
            result["plan_id"] = safe_plan
            result["useful"] = True
            result["remediation_event_id"] = remediation.get("event_id")
            result["remediation_delivery_id"] = remediation_delivery_id
            return result

    def select_health_plan(self, incident_id: str, idempotency_key: str, plan_id: str, actor: str, *, trusted: bool = False) -> dict[str, Any]:
        """Alias for canonical idempotency-key-first callers."""
        return self.record_health_plan_selection(incident_id, plan_id, actor, idempotency_key, trusted=trusted)

    def record_health_progress(self, incident_id: str, *args: Any, receipt_token: str | None = None,
                               receipt_version: str = "") -> dict[str, Any]:
        """Persist only useful health progress receipts.

        Supported call patterns:
        - (actor, progress_mapping, idempotency_key)
        - (idempotency_key, plan_id, step, evidence_refs, progress_fingerprint, heartbeat_at, actor)
        """
        if len(args) == 3 and isinstance(args[1], Mapping):
            actor = str(args[0])
            progress = dict(args[1])
            idempotency_key = str(args[2])
            plan_id = progress.get("plan_id") or ""
            step = progress.get("step") or ""
            evidence_value = progress.get("evidence") or progress.get("evidence_refs") or []
            fingerprint = progress.get("fingerprint") or progress.get("progress_fingerprint") or ""
            heartbeat = bool(progress.get("heartbeat") or progress.get("heartbeat_at"))
        elif len(args) == 7:
            idempotency_key = str(args[0])
            plan_id = args[1]
            step = args[2]
            evidence_value = args[3]
            fingerprint = args[4]
            heartbeat = args[5]
            actor = str(args[6])
        else:
            raise TypeError("record_health_progress expects either (actor, progress, idempotency_key) or (idempotency_key, plan_id, step, evidence_refs, progress_fingerprint, heartbeat_at, actor)")
        if not idempotency_key.strip():
            raise ValidationError("Idempotency-Key is required")
        safe_plan = self._health_text(plan_id or "", 64)
        if receipt_token is not None and receipt_version == "v1":
            bound = self._record_bound_health_progress(
                receipt_token, incident_id, idempotency_key, safe_plan,
                step, evidence_value, fingerprint, heartbeat, actor,
            )
            if bound is not None:
                return bound
        self._require_health_progress_plan(incident_id, safe_plan)
        safe_step, evidence_refs, safe_fingerprint = self._normalize_health_progress(
            step, evidence_value, fingerprint,
        )
        with self._lock, self._receipt_lookup_snapshot():
            self._reject_bound_progress_key(idempotency_key)
            existing = self._connection.execute(
                "SELECT event_id, event_type, payload_json FROM events WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
        if existing is not None:
            try:
                existing_payload = json.loads(str(existing["payload_json"] or "{}"))
            except json.JSONDecodeError:
                existing_payload = {}
            if (
                existing["event_type"] != HEALTH_UPDATE_EVENT_TYPES["progress"]
                or not isinstance(existing_payload, dict)
                or str(existing_payload.get("plan_id") or "") != safe_plan
                or str(existing_payload.get("step") or "") != safe_step
                or list(existing_payload.get("evidence_refs") or []) != evidence_refs
                or str(existing_payload.get("progress_fingerprint") or existing_payload.get("fingerprint") or "") != safe_fingerprint
                or bool(existing_payload.get("heartbeat") in (True, 1, "true", "True", "1")) != bool(heartbeat)
            ):
                raise IdempotencyConflict("Idempotency-Key was already used with different health progress content")
            stored_useful = existing_payload.get("useful") in (True, 1, "true", "True", "1") or existing_payload.get("useful_progress") in (True, 1, "true", "True", "1")
            return {
                "event_id": existing["event_id"],
                "incident_id": incident_id,
                "idempotent": True,
                "payload": existing_payload,
                "useful": stored_useful,
                "useful_progress": stored_useful,
            }
        payload, useful = self._make_health_progress_payload(
            incident_id, safe_plan, safe_step, evidence_refs, safe_fingerprint, heartbeat,
        )
        result = self._record_health_event(
            incident_id,
            idempotency_key,
            HEALTH_UPDATE_EVENT_TYPES["progress"],
            payload,
            actor,
            useful=useful,
        )
        result["useful"] = useful
        result["useful_progress"] = useful
        return result

    def _require_health_progress_plan(self, incident_id, safe_plan):
        if safe_plan and self._health_selected_plan(incident_id) == safe_plan:
            return
        candidates = self._health_plan_candidates(incident_id)
        # A repair-first executor has no plan card: its own pinned plan carries
        # the progress. A card-backed incident keeps the selection gate.
        repair_first = not candidates and safe_plan in _HEALTH_REPAIR_FIRST_PLAN_IDS
        if not repair_first:
            if safe_plan not in candidates:
                raise ValidationError("unknown health plan")
            if self._health_selected_plan(incident_id) != safe_plan:
                raise ValidationError("health progress requires the selected plan")
        elif self._health_selected_plan(incident_id) not in (None, safe_plan):
            raise ValidationError("health progress requires the selected plan")
    def _normalize_health_progress(self, step, evidence_value, fingerprint):
        safe_step = self._health_text(step or "", 128)
        safe_evidence = self._health_value(evidence_value or [])
        if isinstance(safe_evidence, str):
            evidence_refs = [self._health_text(safe_evidence, 128)] if self._health_text(safe_evidence, 128) else []
        elif isinstance(safe_evidence, list):
            evidence_refs = [self._health_text(item, 128) for item in safe_evidence[:10] if self._health_text(item, 128)]
        else:
            bounded_evidence = self._health_text(safe_evidence, 128)
            evidence_refs = [bounded_evidence] if bounded_evidence else []
        safe_fingerprint = self._health_text(fingerprint or "", 128)
        has_progress_content = bool(safe_step or evidence_refs or safe_fingerprint)
        heartbeat_label = safe_step.strip().lower() in {"heartbeat", "keepalive", "heartbeat-only"}
        heartbeat_only = not evidence_refs and heartbeat_label
        if not has_progress_content:
            raise ValidationError("health progress requires a non-empty step, evidence, or fingerprint")
        if heartbeat_only:
            raise ValidationError("heartbeat-only health progress is not accepted")
        return safe_step, evidence_refs, safe_fingerprint

    def _make_health_progress_payload(self, incident_id, safe_plan, safe_step, evidence_refs, safe_fingerprint, heartbeat):
        useful = self._health_progress_useful(incident_id, safe_plan, safe_step, evidence_refs, safe_fingerprint)
        payload = {
            "plan_id": safe_plan,
            "step": safe_step,
            "evidence": evidence_refs[0] if len(evidence_refs) == 1 else evidence_refs,
            "evidence_refs": evidence_refs,
            "fingerprint": safe_fingerprint,
            "progress_fingerprint": safe_fingerprint,
            "heartbeat": bool(heartbeat),
            "useful": useful,
            "useful_progress": useful,
        }
        return payload, useful

    def _record_bound_health_progress(
        self, token, incident_id, key, safe_plan, step, evidence_value, fingerprint, heartbeat, actor,
    ):
        """New writes only. A durable exact receipt is read in its authority snapshot."""
        connection = self._connection
        with self._lock:
            if isinstance(connection, sqlite3.Connection) and connection.in_transaction:
                raise sqlite3.OperationalError("progress receipt requires its own transaction")
            if getattr(connection, "_depth", 0):
                raise sqlite3.OperationalError("progress receipt requires its own transaction")
            with connection:
                # sqlite3's context manager alone does not start a read transaction.
                if isinstance(connection, sqlite3.Connection):
                    connection.execute("BEGIN IMMEDIATE")
                self.authorize_incident(token, incident_id)
                incident = self.get_incident(incident_id)
                if incident is None:
                    raise ValidationError("incident not found")
                scope = self._scope(token, str(incident["project"]))
                identity = progress_receipts.stable_principal(scope, configured=token in self._tokens)
                if identity is None:
                    self._reject_bound_progress_key(key)
                    return None  # Legacy unbound behavior, never a new receipt.
                progress_receipts.require_binding_schema(connection)
                safe_step, evidence_refs, safe_fingerprint = self._normalize_health_progress(
                    step, evidence_value, fingerprint,
                )
                # Bind the exact persisted values. Truncation can leave a
                # trailing space that the final storage sanitizer removes.
                canonical = self._health_payload({
                    "plan_id": safe_plan, "step": safe_step, "evidence_refs": evidence_refs,
                    "progress_fingerprint": safe_fingerprint,
                })
                safe_plan, safe_step = canonical["plan_id"], canonical["step"]
                evidence_refs, safe_fingerprint = canonical["evidence_refs"], canonical["progress_fingerprint"]
                binding = progress_receipts.Binding(
                    incident_id, str(incident["project"]), *identity,
                    progress_receipts.commitment(safe_plan, safe_step, evidence_refs, safe_fingerprint, heartbeat, actor),
                )
                if progress_receipts.blob_equivalent_exists(connection, key):
                    raise IdempotencyConflict("progress receipt is unavailable")
                existing = progress_receipts.lookup(connection, key)
                marker = progress_receipts.event_marker(connection, key)
                if existing is not None:
                    if marker != progress_receipts.VERSION:
                        raise IdempotencyConflict("progress receipt is unavailable")
                    if tuple(existing[index] for index in range(1, 7)) != tuple(binding):
                        raise IdempotencyConflict("Idempotency-Key belongs to a different progress receipt")
                    event = connection.execute(
                        "SELECT event_id,incident_id,event_type,payload_json,payload_sha256 FROM events WHERE idempotency_key=?", (key,),
                    ).fetchone()
                    if (event is None or event["event_id"] != existing[0] or event["incident_id"] != incident_id
                            or event["event_type"] != HEALTH_UPDATE_EVENT_TYPES["progress"]):
                        raise IdempotencyConflict("progress receipt is unavailable")
                    raw_payload = event["payload_json"]
                    if (not isinstance(raw_payload, str) or
                            event["payload_sha256"] != hashlib.sha256(raw_payload.encode()).hexdigest()):
                        raise IdempotencyConflict("progress receipt is unavailable")
                    try:
                        stored = json.loads(raw_payload)
                    except (TypeError, ValueError):
                        raise IdempotencyConflict("progress receipt is unavailable") from None
                    if not isinstance(stored, dict):
                        raise IdempotencyConflict("progress receipt is unavailable")
                    # Check the linked event still carries the committed semantics.
                    if (stored.get("plan_id") != safe_plan or stored.get("step") != safe_step
                            or stored.get("evidence_refs") != evidence_refs
                            or stored.get("progress_fingerprint") != safe_fingerprint
                            or (stored.get("heartbeat") in (True, 1, "true", "True", "1")) != bool(heartbeat)):
                        raise IdempotencyConflict("progress receipt is unavailable")
                    useful = stored.get("useful") in (True, 1, "true", "True", "1") or stored.get("useful_progress") in (True, 1, "true", "True", "1")
                    return {"event_id": event["event_id"], "incident_id": incident_id, "idempotent": True,
                            "payload": stored, "useful": useful, "useful_progress": useful}
                if marker is not None:
                    raise IdempotencyConflict("progress receipt is unavailable")
                if connection.execute("SELECT 1 FROM events WHERE idempotency_key=?", (key,)).fetchone() is not None:
                    return None  # An unbound historic key stays on the legacy route.
                self._require_health_progress_plan(incident_id, safe_plan)
                payload, useful = self._make_health_progress_payload(
                    incident_id, safe_plan, safe_step, evidence_refs, safe_fingerprint, heartbeat,
                )
                safe_payload = self._health_payload(payload)
                payload_json = json.dumps(safe_payload, ensure_ascii=False, sort_keys=True)
                result = self._insert_health_event_locked(
                    incident_id, key, HEALTH_UPDATE_EVENT_TYPES["progress"],
                    safe_payload, payload_json, actor, time.time(), useful, receipt_binding=binding,
                )
                result["useful_progress"] = useful
                return result

    def record_health_verification(self, incident_id: str, *args: Any) -> dict[str, Any]:
        """Persist an independent source verification receipt.

        Supported call patterns:
        - (actor, verification_mapping, idempotency_key)
        - (idempotency_key, source_id, verifier_id, observed_state, evidence_refs, actor)
        """
        if len(args) == 3 and isinstance(args[1], Mapping):
            actor = str(args[0])
            verification = dict(args[1])
            idempotency_key = str(args[2])
            source_id = verification.get("source_id") or ""
            verifier_id = verification.get("verifier_id") or verification.get("source_id") or ""
            verification_id = verification.get("verification_id") or verifier_id
            observed_state = "healthy" if verification.get("healthy") else "degraded"
            fingerprint = verification.get("fingerprint") or verification.get("progress_fingerprint") or ""
            evidence_value = verification.get("evidence") or verification.get("evidence_refs") or []
        elif len(args) == 6:
            idempotency_key = str(args[0])
            source_id = args[1]
            verifier_id = args[2]
            observed_state = args[3]
            evidence_value = args[4]
            actor = str(args[5])
            fingerprint = ""
            verification_id = verifier_id
        else:
            raise TypeError("record_health_verification expects either (actor, verification, idempotency_key) or (idempotency_key, source_id, verifier_id, observed_state, evidence_refs, actor)")
        source_id = self._health_text(source_id or "", 128)
        verifier_id = self._health_text(verifier_id or "", 128)
        safe_actor = self._health_text(actor or "", 128)
        if not source_id or not verifier_id:
            raise ValidationError("health verification requires source and verifier identities")
        if source_id == verifier_id:
            raise ValidationError("health verification must be independent")
        if not safe_actor or safe_actor.lower() in _HEALTH_REMEDIATION_ACTORS:
            raise ValidationError("health verification must come from an independent actor")
        state = self._health_text(observed_state or "", 32).lower()
        if state not in {"healthy", "degraded"}:
            raise ValidationError("verification observed_state must be healthy or degraded")
        safe_evidence = self._health_value(evidence_value or [])
        if isinstance(safe_evidence, str):
            evidence_refs = [self._health_text(safe_evidence, 128)]
        elif isinstance(safe_evidence, list):
            evidence_refs = [self._health_text(item, 128) for item in safe_evidence[:10]]
        else:
            evidence_refs = [self._health_text(safe_evidence, 128)]
        payload = {
            "actor": safe_actor,
            "source_id": source_id,
            "verifier_id": verifier_id,
            "verification_id": self._health_text(verification_id or "", 128),
            "healthy": state == "healthy",
            "observed_state": state,
            "fingerprint": self._health_text(fingerprint or "", 128),
            "evidence": evidence_refs[0] if len(evidence_refs) == 1 else evidence_refs,
            "evidence_refs": evidence_refs,
        }
        result = self._record_health_event(
            incident_id,
            idempotency_key,
            HEALTH_UPDATE_EVENT_TYPES["verification"],
            payload,
            actor,
            useful=state == "healthy",
        )
        if not result.get("idempotent"):
            # A new observation counts once. A replayed receipt repeats the
            # previous observation and never confirms it.
            from .incident_lifecycle import observe_healthy
            with self._lock, self._connection:
                observe_healthy(self, incident_id, state == "healthy")
        result["healthy"] = state == "healthy"
        result["observed_state"] = state
        result["source_id"] = source_id
        result["verifier_id"] = verifier_id
        # A repair-first executor only observes; this independent producer
        # receipt is the first authority that may close such an incident.
        resolved = self._resolve_after_independent_verification(incident_id, payload)
        if resolved:
            result["resolved_incident"] = resolved
        return result

    def resolve_health_incident(self, incident_id: str, source_id: str, verification_id: str, actor: str, elapsed_ms: int | None = None, trace_refs: list[str] | None = None, executor_plan_id: str | None = None) -> dict[str, Any]:
        """Resolve only when the original source has a matching healthy receipt.

        ``executor_plan_id`` names the plan a single repair-first executor ran.
        It replaces a human plan selection for the useful-progress requirement
        only; every other gate, including independent verification and the
        original source fingerprint, still applies unchanged.
        """
        lifecycle = self.incident_lifecycle(incident_id)
        if lifecycle and lifecycle.get('request_id') and lifecycle.get('attempt_id'):
            raise ValidationError('completed attempts require the current authenticated source check')
        current = self.get_incident(incident_id)
        if current is None:
            raise ValidationError("incident not found")
        if self._health_original_event(incident_id) is None:
            raise ValidationError("health intake receipt is required before resolution")
        selected_plan = self._health_selected_plan(incident_id)
        executor_plan = self._health_text(executor_plan_id or "", 64)
        if not selected_plan and not executor_plan:
            raise ValidationError("health incident requires explicit plan selection before resolution")
        progress_plan = selected_plan or executor_plan
        if not self._health_useful_progress_exists(incident_id, progress_plan):
            raise ValidationError("health incident requires useful progress for the selected plan before resolution")
        original = self._health_original_event(incident_id) or {}
        original_source = self._health_text(original.get("source_id") or original.get("producer") or "", 128)
        if original_source and self._health_text(source_id or "", 128) != original_source:
            raise ValidationError("health verification source must match the original source")
        verification = self._health_event_payload(incident_id, HEALTH_UPDATE_EVENT_TYPES["verification"])
        if verification is None:
            raise ValidationError("health verification receipt is required before resolution")
        if self._health_text(verification.get("source_id") or "", 128) != self._health_text(source_id or "", 128):
            raise ValidationError("health verification receipt must match the original source")
        if self._health_text(verification.get("verification_id") or "", 128) != self._health_text(verification_id or "", 128):
            raise ValidationError("health verification receipt does not match the requested verification")
        if not bool(verification.get("healthy")):
            raise ValidationError("health verification receipt must report healthy")
        if not self._health_verification_is_independent(verification):
            raise ValidationError("health verification receipt must come from an independent actor")
        if not self._healthy_verification_matches(incident_id):
            raise ValidationError("health verification receipt must match the original source fingerprint and remain independent")
        if current["state"] == "resolved":
            return current
        original = self._health_original_event(incident_id) or {}
        correlation_id = self._health_text(original.get("correlation_id") or current.get("correlation_id") or "", 256)
        resolved_trace_refs: list[str] = []
        for values in (trace_refs, original.get("evidence_refs"), verification.get("evidence_refs")):
            if not isinstance(values, list):
                continue
            for value in values[:16]:
                bounded = self._health_text(value, 128)
                if bounded and bounded not in resolved_trace_refs:
                    resolved_trace_refs.append(bounded)
        resolved_trace_refs = resolved_trace_refs[:16]
        resolved_payload = {
            "source_id": source_id,
            "verification_id": verification_id,
            "resolved_by": actor,
            "elapsed_ms": elapsed_ms if elapsed_ms is not None else 0,
            "trace_refs": resolved_trace_refs,
        }
        if not selected_plan and executor_plan:
            resolved_payload["plan_id"] = executor_plan
            resolved_payload["selection"] = "repair_first_executor"
        if correlation_id:
            resolved_payload["correlation_id"] = correlation_id
        self._record_health_event(
            incident_id,
            f"{incident_id}:health.resolved:{verification_id}",
            "health.resolved",
            resolved_payload,
            actor,
            useful=True,
        )
        resolved = self._transition(incident_id, "resolved", actor)
        with self._lock, self._connection:
            resolved_delivery_id = self.schedule_health_outcome(incident_id, "resolved", "verified-recovery")
        return {**resolved, "resolved_delivery_id": resolved_delivery_id}

    def _healthy_verification_matches(self, incident_id: str) -> bool:
        incident = self.get_incident(incident_id)
        if incident is None or not str(incident.get("event_type") or "").startswith("health."):
            return True
        # One green is a sample, not a recovery: the episode closes only after
        # the source confirmed the target healthy again, later than the first
        # green and inside the bounded recovery window.
        from .incident_lifecycle import sustained_healthy
        if not sustained_healthy(self, incident_id):
            return False
        original = self._health_original_event(incident_id)
        if not isinstance(original, dict):
            return False
        source_id = str(original.get("source_id") or original.get("producer") or "").strip()
        fingerprint = str(original.get("source_fingerprint") or "").strip()
        rows = self._connection.execute(
            "SELECT payload_json FROM events WHERE incident_id = ? AND event_type = ? ORDER BY created_at DESC, rowid DESC",
            (incident_id, HEALTH_UPDATE_EVENT_TYPES["verification"]),
        ).fetchall()
        for row in rows:
            try:
                payload = json.loads(str(row["payload_json"]))
            except json.JSONDecodeError:
                continue
            if not isinstance(payload, dict):
                continue
            if not bool(payload.get("healthy")):
                continue
            if source_id and str(payload.get("source_id") or "").strip() != source_id:
                continue
            if fingerprint and str(payload.get("fingerprint") or "").strip() != fingerprint:
                continue
            if not self._health_verification_is_independent(payload):
                continue
            return True
        return False

    def _health_verification_is_independent(self, verification: Mapping[str, Any]) -> bool:
        """Apply one fail-closed authority predicate to every resolution path."""
        source_id = self._health_text(verification.get("source_id") or "", 128)
        verifier_id = self._health_text(verification.get("verifier_id") or "", 128)
        verification_id = self._health_text(verification.get("verification_id") or "", 128)
        actor = self._health_text(verification.get("actor") or "", 128)
        return bool(source_id and verifier_id and verification_id and actor) and source_id != verifier_id and actor.lower() not in _HEALTH_REMEDIATION_ACTORS

    def _require_health_resolution_gate(self, incident_id: str) -> None:
        incident = self.get_incident(incident_id)
        if incident is None:
            raise ValidationError("incident not found")
        if not str(incident.get("event_type") or "").startswith("health."):
            return
        selected_plan = self._health_selected_plan(incident_id)
        if not selected_plan:
            raise ValidationError("health incident requires explicit plan selection before resolution")
        if not self._health_useful_progress_exists(incident_id, selected_plan):
            raise ValidationError("health incident requires useful progress for the selected plan before resolution")
        if not self._healthy_verification_matches(incident_id):
            raise ValidationError("health incident requires independent healthy verification before resolution")

    def list_incidents_for_context(self, project: str, recipients: Sequence[str], query: str = "",
                                   include_resolved: bool = False, limit: int = 20) -> dict[str, Any]:
        """Return the bounded incident context of one project for a read-only client.

        A caller that answers a person about incidents needs the same bounded
        view: the incidents of its own recipients, newest and most severe
        first. The scope comes from the caller, never from a body, and the
        result carries no credential and no delivery instruction.
        """
        audiences = [str(item).strip() for item in recipients if str(item).strip()]
        if not audiences:
            raise ValidationError("at least one recipient is required")
        bound = max(1, min(int(limit), 50))
        where = "recipient IN (" + ",".join("?" for _ in audiences) + \
            ") AND kind = 'incident' AND event_type IS NOT 'operator.call_test'"
        params: list[Any] = [*audiences]
        if str(project) != "*":
            where = "project = ? AND " + where
            params.insert(0, str(project))
        if include_resolved:
            where += " AND state NOT IN ('discarded','closed_silent') AND (state != 'resolved' OR resolved_at >= ?)"
            params.append(time.time() - 86400)
        else:
            where += " AND state NOT IN ('resolved','discarded','closed_silent')"
        terms = [term for term in str(query or "").casefold().split() if term][:8]
        for term in terms:
            where += " AND (lower(COALESCE(title,'')) LIKE ? OR lower(COALESCE(body,'')) LIKE ? OR lower(project) LIKE ?)"
            pattern = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            params.extend([pattern, pattern, pattern])
        # This view must answer while a writer waits for the store's write lock.
        # The separate mesh read connection serializes itself; a shared SQLite
        # connection still needs the center lock. The two statements may then
        # observe different instants, which a bounded context view tolerates.
        from .open_incidents import broken_window_seconds, project_open_incidents
        with (self._lock if self._read_connection is self._connection else nullcontext()):
            window = broken_window_seconds(self._read_connection)
            total = self._read_connection.execute(
                "SELECT count(*) FROM incidents WHERE " + where, params).fetchone()[0]
            rows = self._read_connection.execute(
                "SELECT id, project, state, severity, title, body, created_at, updated_at, resolved_at, occurrences FROM incidents WHERE "
                + where + " ORDER BY CASE severity WHEN 'emergency' THEN 6 WHEN 'critical' THEN 5 "
                "WHEN 'important' THEN 4 WHEN 'notice' THEN 3 WHEN 'info' THEN 2 ELSE 1 END DESC, updated_at DESC LIMIT ?",
                (*params, bound)).fetchall()
        items = []
        for row in rows:
            items.append({
                "id": str(row["id"]), "project": str(row["project"]), "state": str(row["state"]),
                "severity": str(row["severity"]), "title": str(row["title"] or "")[:600],
                "body": str(row["body"] or "")[:2000],
                "created_at": float(row["created_at"] or 0),
                "updated_at": float(row["updated_at"] or 0),
                "resolved_at": float(row["resolved_at"]) if row["resolved_at"] else None,
            })
        triage = project_open_incidents([dict(item, occurrences=row['occurrences']) for item, row in zip(items, rows)],
                                        now=time.time(), broken_window=window)
        triage["folded_count"] += max(0, int(total) - len(items))
        return {
            "schema": "noticeplace.incident.context.v1", "project": str(project),
            "audiences": audiences, "total_in_scope": int(total), "returned": len(items),
            "truncated": int(total) > len(items), "includes_recent_resolved": bool(include_resolved),
            "incidents": items, "triage": triage,
        }

    def incident_session_binding(self, incident_id: str) -> dict[str, Any]:
        """Return the investigation session that is really linked to one incident.

        The session is read from the incident's own events, never from a
        supplied identifier, so a caller cannot name a foreign session.
        """
        with self._lock:
            row = self._connection.execute(
                "SELECT payload_json FROM events WHERE incident_id = ? AND event_type IN "
                "('health.diagnosis_session_started', 'health.orchestrator_session_started', "
                "'health.remediation_session_started') ORDER BY created_at DESC, rowid DESC LIMIT 1",
                (str(incident_id),)).fetchone()
        payload: Mapping[str, Any] = {}
        if row is not None:
            try:
                value = json.loads(row["payload_json"] or "{}")
            except (TypeError, ValueError):
                value = {}
            if isinstance(value, Mapping):
                payload = value
        harness = str(payload.get("harness") or "").lower()
        session_id = str(payload.get("session_id") or "")[:256]
        linked = bool(session_id and harness in {"codex", "hermes", "opencode", "zcode"})
        return {"has_session": linked, "session_id": session_id if linked else "",
                "session_harness": harness if linked else ""}

    def get_incident(self, incident_id: str) -> dict[str, Any] | None:
        """Return the current incident record, or None when it has never existed."""
        with self._lock:
            incident = self._row(self._connection.execute("SELECT * FROM incidents WHERE id = ?", (incident_id,)).fetchone())
            if incident is not None:
                project, recipient = str(incident["project"]), str(incident["recipient"])
                collapse, dedup = str(incident.get("collapse_key") or incident["dedup_key"]), str(incident["dedup_key"])
                incident["notifications_muted"] = self._notification_scope_muted(project, recipient, collapse) \
                    or self._notification_scope_muted(project, recipient, dedup) \
                    or self._notification_prefix_muted(project, recipient, collapse, dedup)
                incident["lifecycle"] = self.incident_lifecycle(incident_id)
                jobs = self._connection.execute(
                    "SELECT id,status,result_json,last_error FROM deliveries WHERE incident_id=? AND channel='gptadmin.agent:health-diagnosis' ORDER BY created_at",
                    (incident_id,)).fetchall()
                incident['diagnosis_jobs'] = []
                if jobs and incident['state'] != 'resolved':
                    if str(jobs[-1]['last_error'] or '').startswith('Herder недоступен'):
                        incident['repair_note'] = jobs[-1]['last_error']
                    elif not incident['lifecycle']:
                        incident['repair_note'] = 'У источника нет проверки. Ждём прекращения сигнала.'
                for job in jobs:
                    try:
                        receipt = json.loads(job['result_json'] or '{}')
                    except (ValueError, TypeError):
                        receipt = {}
                    if not isinstance(receipt, dict) or receipt.get('route_id') not in LOOP_ROUTES:
                        continue
                    agent = receipt.get('agent_receipt') if isinstance(receipt.get('agent_receipt'), dict) else {}
                    incident['diagnosis_jobs'].append({'delivery_id': job['id'], 'delivery_status': job['status'],
                        'status': receipt.get('status', 'unknown'), **{key: agent.get(key, '') for key in
                            ('project', 'operation_id', 'session_id', 'harness')},
                        **{key: receipt[key] for key in ('result', 'error', 'diagnostic', 'admission_failure') if key in receipt}})
            return incident

    def incident_lifecycle(self, incident_id: str) -> dict[str, Any] | None:
        from .incident_lifecycle import view
        return view(self, incident_id)

    def record_work_finished(self, token: str, incident_id: str, key: str, body: Mapping[str, Any]) -> dict[str, Any]:
        from .incident_lifecycle import finish
        return finish(self, token, incident_id, key, body)

    def due_source_checks(self, token: str, project: str, source_id: str, limit: int = 20) -> list[dict[str, Any]]:
        from .incident_lifecycle import due_checks
        return due_checks(self, token, project, source_id, limit)

    def source_checks_page(self, token: str, project: str, source_id: str, *, limit=20, cursor=None, wait_seconds=0):
        from .incident_lifecycle import due_checks_page
        return due_checks_page(self, token, project, source_id, limit=limit, cursor=cursor, wait_seconds=wait_seconds)

    def record_source_check(self, token: str, incident_id: str, key: str, body: Mapping[str, Any]) -> dict[str, Any]:
        from .incident_lifecycle import check
        return check(self, token, incident_id, key, body)

    def _notification_scope_muted(self, project: str, recipient: str, dedup_key: str) -> bool:
        row = self._connection.execute(
            "SELECT unmuted_at FROM notification_mutes WHERE project = ? AND recipient = ? AND dedup_key = ?",
            (project, recipient, dedup_key),
        ).fetchone()
        return row is not None and row["unmuted_at"] is None

    def _notification_prefix_muted(self, project: str, recipient: str, *keys: str) -> bool:
        """Whether an active prefix rule covers any of these dedup keys.

        Producers embed a varying detail in dedup keys (fail2ban embeds the
        banned IP), so «Отключить такие» stores the stable key prefix and the
        next event of the same source never escapes the mute with a new key.
        """
        rows = self._connection.execute(
            "SELECT dedup_key FROM notification_mutes WHERE project = ? AND recipient = ? AND match_mode = 'prefix' AND unmuted_at IS NULL",
            (project, recipient),
        ).fetchall()
        prefixes = [str(row["dedup_key"]) for row in rows]
        return any(key.startswith(prefix) for key in keys for prefix in prefixes)

    @staticmethod
    def _notification_mute_prefix(dedup_key: str) -> str:
        """Use an explicit known family; never guess which suffix is variable."""
        from .notification_mute_policy import fail2ban_family
        family = fail2ban_family(dedup_key)
        if family:
            return family
        return str(dedup_key)

    def _apply_source_severity(self, event: Mapping[str, Any], project: str, recipient: str) -> Mapping[str, Any]:
        """Apply the operator's «изменить важность» rule for this source.

        The producer severity stays in the durable event payload for the
        idempotency contract; the effective severity drives the incident card
        and every routing threshold from this event on.
        """
        row = self._connection.execute(
            "SELECT severity FROM source_severity_overrides WHERE project = ? AND recipient = ?",
            (project, recipient),
        ).fetchone()
        if row is None or str(row["severity"]) == str(event["severity"]):
            return event
        applied = dict(event)
        applied["severity"] = str(row["severity"])
        self._audit(None, "source_severity_applied", "policy", {
            "project": project, "recipient": recipient,
            "producer_severity": str(event["severity"]), "severity": str(row["severity"]),
        })
        return applied

    def set_source_severity(self, incident_id: str, severity: str, actor: str) -> dict[str, Any]:
        """Set the operator's per-source notification importance from a card button."""
        if severity not in SEVERITIES:
            raise ValidationError("unsupported severity")
        with self._lock, self._connection:
            incident = self._connection.execute(
                "SELECT project, recipient FROM incidents WHERE id = ?", (incident_id,)
            ).fetchone()
            if incident is None:
                raise ValidationError("incident not found")
            project, recipient = str(incident["project"]), str(incident["recipient"])
            self._connection.execute(
                "INSERT INTO source_severity_overrides(project, recipient, severity, updated_at, updated_by) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(project, recipient) DO UPDATE SET "
                "severity=excluded.severity, updated_at=excluded.updated_at, updated_by=excluded.updated_by",
                (project, recipient, severity, time.time(), actor[:128]),
            )
            self._audit(incident_id, "source_severity_changed", actor, {"project": project, "severity": severity})
            return {"incident_id": incident_id, "project": project, "recipient": recipient, "severity": severity}

    def get_source_severity(self, incident_id: str) -> dict[str, Any]:
        """Read the current per-source importance rule for one card's picker."""
        with self._lock:
            incident = self._connection.execute(
                "SELECT project, recipient, severity FROM incidents WHERE id = ?", (incident_id,)
            ).fetchone()
            if incident is None:
                raise ValidationError("incident not found")
            row = self._connection.execute(
                "SELECT severity, updated_at, updated_by FROM source_severity_overrides WHERE project = ? AND recipient = ?",
                (str(incident["project"]), str(incident["recipient"])),
            ).fetchone()
            return {
                "incident_id": incident_id,
                "project": str(incident["project"]),
                "incident_severity": str(incident["severity"]),
                "override_severity": str(row["severity"]) if row is not None else None,
                "updated_at": float(row["updated_at"]) if row is not None else None,
                "updated_by": str(row["updated_by"]) if row is not None else None,
            }

    @staticmethod
    def _like_prefix_pattern(prefix: str) -> str:
        """Escape one stored prefix for a LIKE pattern that matches its keys."""
        escaped = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        return escaped + "%"

    @staticmethod
    def _notification_mute_rule(incident: Mapping[str, Any], scope: str = "source") -> tuple[str, str]:
        """One notification scope for display, CAS and mutation; AI keeps its own key."""
        collapse, dedup = incident["collapse_key"], str(incident["dedup_key"])
        if scope == "source" and not collapse:
            key = NotificationCenter._notification_mute_prefix(dedup)
            return key, "prefix" if key != dedup else "exact"
        return str(collapse or dedup), "exact"

    def set_incident_notifications_muted(self, incident_id: str, muted: bool, actor: str, scope: str = "source") -> dict[str, Any]:
        """Mute or restore one notification scope of this incident's source.

        scope="source" (Telegram button) widens a familyless dedup key to its
        stable prefix, so varying keys of the same source stay silenced.
        scope="exact" (explicit API request) keeps the documented
        one-scope contract.
        """
        if not isinstance(scope,str) or scope not in {"source", "exact"}:
            raise ValidationError("invalid notification mute scope")
        with self._lock, self._connection:
            incident = self._connection.execute(
                "SELECT project, recipient, dedup_key, collapse_key, state, consumer_id FROM incidents WHERE id = ?", (incident_id,)
            ).fetchone()
            if incident is None:
                raise ValidationError("incident not found")
            project, recipient = str(incident["project"]), str(incident["recipient"])
            collapse = str(incident["collapse_key"]) if incident["collapse_key"] else None
            dedup = str(incident["dedup_key"])
            primary = collapse or dedup
            mute_key, match_mode = self._notification_mute_rule(incident, scope)
            was_muted = self._notification_scope_muted(project, recipient, primary) \
                or self._notification_scope_muted(project, recipient, dedup) \
                or self._notification_prefix_muted(project, recipient, primary, dedup)
            was_rule_muted = self._notification_scope_muted(project, recipient, mute_key) or (
                not muted and match_mode == "exact" and self._notification_scope_muted(project, recipient, dedup))
            now = time.time()
            if muted:
                self._connection.execute(
                    "INSERT INTO notification_mutes(project, recipient, dedup_key, muted_at, muted_by, unmuted_at, unmuted_by, match_mode) "
                    "VALUES (?, ?, ?, ?, ?, NULL, NULL, ?) ON CONFLICT(project, recipient, dedup_key) DO UPDATE SET "
                    "muted_at=excluded.muted_at, muted_by=excluded.muted_by, unmuted_at=NULL, unmuted_by=NULL, match_mode=excluded.match_mode, revision=notification_mutes.revision+1",
                    (project, recipient, mute_key, now, actor, match_mode),
                )
                # A claimed delivery has not crossed the external send boundary
                # yet; changing its state makes the worker's lease check fail.
                # Prefix rules stop the queued cards of the covered keys too,
                # not only the exact key of this incident.
                covered = "(" + " OR ".join([
                    "COALESCE(collapse_key,dedup_key) = ?",
                    "dedup_key LIKE ? ESCAPE '\\'",
                ] if match_mode == "prefix" else ["COALESCE(collapse_key,dedup_key) = ?"]) + ")"
                covered_params = (mute_key, self._like_prefix_pattern(mute_key)) if match_mode == "prefix" else (mute_key,)
                self._connection.execute(
                    "UPDATE deliveries SET status = 'cancelled', last_error = 'notifications disabled by operator', updated_at = ? "
                    f"WHERE incident_id IN (SELECT id FROM incidents WHERE project = ? AND recipient = ? AND {covered}) "
                    "AND status IN ('queued', 'claimed') AND channel NOT LIKE 'gptadmin.agent:%' "
                    'AND target_json NOT LIKE \'%"repair_question_clear": true%\'',
                    (now, project, recipient, *covered_params),
                )
            else:
                # Migration retires only exact rows from its CAS preview. Any
                # remaining exact IP mute is independent; a family toggle must
                # not undo it, including when clicked on that IP's own card.
                restore_keys = (mute_key, mute_key) if match_mode == "prefix" else (primary, dedup)
                self._connection.execute(
                    "UPDATE notification_mutes SET unmuted_at = ?, unmuted_by = ?, revision = revision + 1 "
                    "WHERE project = ? AND recipient = ? AND unmuted_at IS NULL AND dedup_key IN (?, ?)",
                    (now, actor, project, recipient, *restore_keys),
                )
                if (was_muted and not self.get_incident(incident_id)["notifications_muted"]
                        and str(incident["state"]) in DELIVERABLE_STATES):
                    previous = self._connection.execute(
                        "SELECT channel, target_json FROM deliveries WHERE incident_id = ? AND (channel LIKE 'telegram.%' AND channel NOT LIKE '%.call') "
                        "ORDER BY created_at DESC, id DESC LIMIT 1",
                        (incident_id,),
                    ).fetchone()
                    channel = str(previous["channel"]) if previous is not None else self._initial_channel_for_profile(str(incident["consumer_id"] or "") or None)
                    try:
                        target = json.loads(previous["target_json"] or "{}") if previous is not None else {}
                    except (TypeError, ValueError):
                        target = {}
                    self._schedule_delivery(incident_id, channel, f"notifications-restored:{int(now)}", now, target)
            self._audit(
                incident_id,
                "notifications_muted" if muted else "notifications_unmuted",
                actor,
                {"project": project, "scope": match_mode, "dedup_key": mute_key, "idempotent": was_rule_muted == muted},
            )
            return {
                "incident_id": incident_id,
                "notifications_muted": bool(self.get_incident(incident_id)["notifications_muted"]),
                "idempotent": was_rule_muted == muted,
                "project": project,
                "scope": match_mode,
                "dedup_key": mute_key,
            }

    def _incident_rule_scope(self, incident_id: str) -> tuple[str, str, str]:
        row = self._connection.execute(
            "SELECT project, recipient, COALESCE(collapse_key, dedup_key) AS rule_key "
            "FROM incidents WHERE id = ?", (incident_id,),
        ).fetchone()
        if row is None:
            raise ValidationError("incident not found")
        return str(row["project"]), str(row["recipient"]), str(row["rule_key"])

    def _ai_source_identity(self, incident_id: str, event: Mapping[str, Any] | None = None) -> tuple[str, str, str]:
        """Resolve a concrete source + original dedup key, never Telegram family."""
        row = self._connection.execute(
            "SELECT dedup_key FROM incidents WHERE id=?", (incident_id,),
        ).fetchone()
        if row is None:
            raise ValidationError("incident not found")
        if event is None:
            # Pin a stable source for the incident link; never select latest
            # cross-host event from a grouped or repeated card.
            source_row = self._connection.execute(
                "SELECT payload_json FROM events WHERE incident_id=? ORDER BY created_at, rowid LIMIT 1",
                (incident_id,),
            ).fetchone()
            try:
                event = json.loads(source_row["payload_json"]) if source_row else {}
            except (TypeError, ValueError):
                event = {}
        if not isinstance(event, Mapping):
            event = {}
        source_id, reason = str(event.get("source_id") or ""), str(row["dedup_key"])
        # An opaque key prevents arbitrary delimiters or lookalike source names
        # from changing the exact-match boundary.
        return source_id, reason, notification_rule_source_key(source_id, reason)

    def _notification_rule_auto_ai_enabled(
        self, incident_id: str, event: Mapping[str, Any] | None = None,
    ) -> bool:
        scope = self._incident_rule_scope(incident_id)
        row = self._connection.execute(
            "SELECT auto_ai_by_source FROM notification_mutes WHERE project=? AND recipient=? AND dedup_key=?",
            scope,
        ).fetchone()
        if row is None:
            return True
        try:
            options = json.loads(row["auto_ai_by_source"] or "{}")
        except (ValueError, TypeError):
            raise ValidationError("invalid existing auto AI rule")
        if not isinstance(options, dict):
            raise ValidationError("invalid existing auto AI rule")
        return options.get(self._ai_source_identity(incident_id, event)[2], True) is not False

    def notification_rule_settings(self, incident_id: str) -> dict[str, Any]:
        """Read one existing mute scope and its independent AI-autostart flag."""
        with self._lock:
            return read_notification_rule_settings(self._connection, incident_id)

    def set_notification_rule_option(
        self, incident_id: str, option: str, enabled: bool, expected_revision: int, actor: str,
    ) -> dict[str, Any]:
        """CAS on the existing rule scope; no other project/recipient is writable."""
        if option not in {"notifications", "auto_ai"} or type(enabled) is not bool:
            raise ValidationError("invalid notification rule option")
        if type(expected_revision) is not int or expected_revision < 0:
            raise ValidationError("invalid rule revision")
        if not actor or len(actor) > 128:
            raise ValidationError("invalid actor")
        with self._lock, self._connection:
            # Serialize the read/compare/write across admin and worker processes,
            # not just threads in this NotificationCenter instance.
            # MeshConnection.__enter__ already holds the Dqlite writer lease.
            # sqlite3.Connection.__enter__ does NOT acquire a write lock until
            # the first mutation; explicitly lock only that native SQLite case.
            if isinstance(self._connection, sqlite3.Connection):
                self._connection.execute("BEGIN IMMEDIATE")
            current = self.notification_rule_settings(incident_id)
            if current["revision"] != expected_revision:
                raise ValidationError("rule settings changed; reload before saving")
            if option == "notifications":
                if current["notifications_enabled"] != enabled:
                    self.set_incident_notifications_muted(incident_id, not enabled, actor)
            elif current["auto_ai_enabled"] != enabled:
                scope = self._incident_rule_scope(incident_id)
                source, reason, source_key = self._ai_source_identity(incident_id)
                now = time.time()
                row = self._connection.execute(
                    "SELECT auto_ai_by_source FROM notification_mutes "
                    "WHERE project=? AND recipient=? AND dedup_key=?", scope,
                ).fetchone()
                options = json.loads(row["auto_ai_by_source"] or "{}") if row else {}
                if not isinstance(options, dict):
                    raise ValidationError("invalid existing auto AI rule")
                options[source_key] = enabled
                self._connection.execute(
                    "INSERT INTO notification_mutes "
                    "(project, recipient, dedup_key, muted_at, muted_by, unmuted_at, unmuted_by, auto_ai_by_source, revision) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0) "
                    "ON CONFLICT(project, recipient, dedup_key) DO UPDATE SET "
                    "auto_ai_by_source=excluded.auto_ai_by_source, revision=notification_mutes.revision+1",
                    (*scope, now, actor, now, actor, json.dumps(options, sort_keys=True)),
                )
                # Only future automatic scheduling changes. Existing claimed,
                # queued and manually requested sessions retain their owner.
                self._audit(incident_id, "notification_rule_ai_changed", actor,
                            {"project": scope[0], "recipient": scope[1],
                             "source_id": source, "dedup_key": reason, "auto_ai_enabled": enabled})
            return self.notification_rule_settings(incident_id)

    def list_notification_mutes(self, active_only: bool = True, project: str | None = None) -> list[dict[str, Any]]:
        """List notification scopes so an operator can restore one without Telegram."""
        with self._lock:
            clauses: list[str] = []
            params: list[str] = []
            if active_only:
                clauses.append("unmuted_at IS NULL")
            if project:
                clauses.append("project = ?")
                params.append(project)
            where = "WHERE " + " AND ".join(clauses) if clauses else ""
            rows = self._connection.execute(
                f"SELECT project, recipient, dedup_key, match_mode, muted_at, muted_by, unmuted_at, unmuted_by FROM notification_mutes {where} ORDER BY muted_at DESC",
                params,
            ).fetchall()
            return [dict(row) for row in rows]

    def list_incidents(self) -> list[dict[str, Any]]:
        """Return incidents newest first for the initial inbox/API implementation."""
        with self._lock:
            return [dict(row) for row in self._connection.execute("SELECT * FROM incidents ORDER BY updated_at DESC").fetchall()]

    @classmethod
    def _history_safe_value(cls, value: Any, depth: int = 0) -> Any:
        """Bound and redact audit values before exposing them to the operator UI."""
        if depth >= 5:
            return "[truncated]"
        if isinstance(value, Mapping):
            return {
                str(key): cls._history_safe_value(nested, depth + 1)
                for key, nested in value.items()
                if not any(word in str(key).lower() for word in ("secret", "token", "password", "credential", "authorization"))
            }
        if isinstance(value, list):
            return [cls._history_safe_value(item, depth + 1) for item in value[:50]]
        if isinstance(value, str):
            return value[:2000]
        return value

    @classmethod
    def _history_payload(cls, raw: str | None) -> Any:
        try:
            value = json.loads(raw or "{}")
        except json.JSONDecodeError:
            value = {"value": raw or ""}
        return cls._history_safe_value(value)

    def list_event_history(self, limit: int = 100, query: str | None = None) -> list[dict[str, Any]]:
        """Return a bounded event-to-outcome history for the protected operator UI."""
        bounded_limit = min(max(int(limit), 1), 500)
        terms = [str(query or "").strip().lower()]
        params: list[Any] = []
        where = ""
        if terms[0]:
            where = "WHERE lower(COALESCE(e.event_type, i.kind, '')) LIKE ? OR lower(COALESCE(e.producer, '')) LIKE ? OR lower(COALESCE(e.plugin, '')) LIKE ? OR lower(COALESCE(e.correlation_id, '')) LIKE ? OR lower(i.id) LIKE ? OR lower(i.title) LIKE ?"
            params = [f"%{terms[0]}%"] * 6
        with self._lock:
            rows = self._connection.execute(
                f"SELECT e.event_id, e.incident_id, e.created_at AS event_created_at, e.event_type, e.producer, e.plugin, e.correlation_id, e.parent_event_id, e.parent_incident_id, e.peer_ip, e.source_ip, e.proxy_ip, e.forwarded_for, i.project, i.recipient, i.kind, i.severity, i.title, i.state, i.occurrences, i.updated_at FROM events e JOIN incidents i ON i.id = e.incident_id {where} ORDER BY e.created_at DESC LIMIT ?",
                (*params, bounded_limit),
            ).fetchall()
            history: list[dict[str, Any]] = []
            for row in rows:
                incident_id = str(row["incident_id"])
                children = self._connection.execute(
                    "SELECT i.id AS incident_id, i.event_type, i.title, i.state, i.updated_at, e.event_id FROM incidents i LEFT JOIN events e ON e.incident_id = i.id WHERE i.parent_incident_id = ? GROUP BY i.id ORDER BY i.created_at",
                    (incident_id,),
                ).fetchall()
                deliveries = self._connection.execute(
                    "SELECT id, channel, status, attempt, last_error, due_at, created_at, updated_at, result_json FROM deliveries WHERE incident_id = ? ORDER BY created_at",
                    (incident_id,),
                ).fetchall()
                audit = self._connection.execute(
                    "SELECT type, actor, payload_json, created_at FROM audit_events WHERE incident_id = ? ORDER BY created_at",
                    (incident_id,),
                ).fetchall()
                notification_rows = [
                    {
                        "delivery_id": str(delivery["id"]),
                        "channel": str(delivery["channel"]),
                        "status": str(delivery["status"]),
                        "attempt": int(delivery["attempt"] or 0),
                        "last_error": delivery["last_error"],
                        "due_at": delivery["due_at"],
                        "created_at": delivery["created_at"],
                        "updated_at": delivery["updated_at"],
                        "result": self._history_payload(delivery["result_json"]),
                    }
                    for delivery in deliveries
                ]
                counts: dict[str, int] = {}
                for item in notification_rows:
                    counts[item["status"]] = counts.get(item["status"], 0) + 1
                audit_items = [
                    {"type": audit_row["type"], "actor": audit_row["actor"], "created_at": audit_row["created_at"], "payload": self._history_payload(audit_row["payload_json"])}
                    for audit_row in audit
                ]
                health_plans: list[dict[str, str]] = []
                for audit_item in reversed(audit_items):
                    if audit_item["type"] != "health.plans_attached" or not isinstance(audit_item["payload"], Mapping):
                        continue
                    raw_plans = audit_item["payload"].get("plans")
                    if not isinstance(raw_plans, list) or not 1 <= len(raw_plans) <= 4:
                        break
                    projected_plans = [
                        {
                            "plan_id": str(plan.get("plan_id") or plan.get("id") or "").strip()[:64],
                            "title": str(plan.get("title") or plan.get("plan_id") or plan.get("id") or "").strip()[:128],
                        }
                        for plan in raw_plans
                        if isinstance(plan, Mapping)
                    ]
                    if (
                        len(projected_plans) == len(raw_plans)
                        and all(plan["plan_id"] and plan["title"] for plan in projected_plans)
                        and len({plan["plan_id"] for plan in projected_plans}) == len(raw_plans)
                    ):
                        health_plans = projected_plans
                    break
                history.append({
                    "event_id": str(row["event_id"]),
                    "incident_id": incident_id,
                    "project": str(row["project"]),
                    "recipient": str(row["recipient"]),
                    "event_type": str(row["event_type"] or row["kind"]),
                    "kind": str(row["kind"]),
                    "severity": str(row["severity"]),
                    "title": str(row["title"]),
                    "producer": row["producer"],
                    "plugin": row["plugin"],
                    "correlation_id": row["correlation_id"],
                    "parent_event_id": row["parent_event_id"],
                    "parent_incident_id": row["parent_incident_id"],
                    "peer_ip": row["peer_ip"],
                    "source_ip": row["source_ip"],
                    "proxy_ip": row["proxy_ip"],
                    "forwarded_for": row["forwarded_for"],
                    "state": str(row["state"]),
                    "occurrences": int(row["occurrences"]),
                    "event_created_at": row["event_created_at"],
                    "updated_at": row["updated_at"],
                    "children": [dict(child) for child in children],
                    "notifications": notification_rows,
                    "outcome": {"incident_state": str(row["state"]), "notification_counts": counts},
                    "health_plans": health_plans,
                    "audit": audit_items,
                })
            return history

    def _latest_choice_event(self, incident_id: str) -> dict[str, Any] | None:
        """Return the newest validated opaque choice presentation for an incident."""
        rows = self._connection.execute(
            "SELECT payload_json FROM events WHERE incident_id = ? ORDER BY created_at DESC",
            (incident_id,),
        ).fetchall()
        for row in rows:
            try:
                event = json.loads(str(row["payload_json"] or "{}"))
            except (TypeError, ValueError):
                continue
            if not isinstance(event, Mapping):
                continue
            request_id = str(event.get("choice_request_id") or "").strip()
            choices = event.get("choices")
            if not _CHOICE_REQUEST_ID_RE.fullmatch(request_id) or not isinstance(choices, list) or not 2 <= len(choices) <= 4:
                continue
            normalized: list[dict[str, str]] = []
            seen: set[str] = set()
            valid = True
            for choice in choices:
                if not isinstance(choice, Mapping) or set(choice) != {"choice_id", "label"}:
                    valid = False
                    break
                choice_id = str(choice.get("choice_id") or "").strip()
                label = choice.get("label")
                if not _CHOICE_ID_RE.fullmatch(choice_id) or not isinstance(label, str) or not 1 <= len(label.strip()) <= 128 or choice_id in seen:
                    valid = False
                    break
                seen.add(choice_id)
                normalized.append({"choice_id": choice_id, "label": label.strip()})
            if valid:
                return {"choice_request_id": request_id, "choices": normalized}
        return None

    def latest_choice_request(self, incident_id: str) -> dict[str, Any] | None:
        """Expose one incident's validated opaque choice presentation."""
        with self._lock:
            if self.get_incident(incident_id) is None:
                raise ValidationError("incident not found")
            return self._latest_choice_event(incident_id)

    def get_telegram_choice(self, incident_id: str, choice_id: str) -> dict[str, str]:
        """Resolve an opaque Telegram choice to its pending request identity."""
        with self._lock:
            if self.get_incident(incident_id) is None:
                raise ValidationError("incident not found")
            presentation = self._latest_choice_event(incident_id)
            if presentation is None:
                raise ValidationError("choice request not found")
            if self.get_incident(incident_id)['state'] == 'resolved' and self.selection_receipt(presentation['choice_request_id']) is None:
                raise ValidationError('Вопрос закрыт вместе с инцидентом; новый ответ не принимается')
            choice_ids = [str(item["choice_id"]) for item in presentation["choices"]]
            if choice_id.isdigit() and int(choice_id) < len(choice_ids):
                choice_id = choice_ids[int(choice_id)]
            if choice_id not in choice_ids:
                raise ValidationError("choice does not belong to incident")
            label = next(str(item["label"]) for item in presentation["choices"] if str(item["choice_id"]) == choice_id)
            return {"request_id": str(presentation["choice_request_id"]), "choice_id": choice_id, "label": label}

    def record_telegram_choice(self, incident_id: str, choice_id: str, actor: str, request_id: str, status: str) -> None:
        """Audit a choice callback without persisting executable goal text."""
        if not _CHOICE_REQUEST_ID_RE.fullmatch(request_id) or not _CHOICE_ID_RE.fullmatch(choice_id):
            raise ValidationError("choice callback identity is invalid")
        with self._lock, self._connection:
            self._audit(
                incident_id,
                "telegram_choice_selected",
                actor,
                {"choice_id": choice_id, "request_id": request_id, "status": status[:64]},
            )

    def record_selection_receipt(
        self,
        *,
        request_id: str,
        incident_id: str,
        choice_id: str,
        label: str,
        actor: str,
        source: str,
        chat_id: str = "",
        message_id: int | None = None,
    ) -> dict[str, Any]:
        """Store the single canonical answer for one question or choice request.

        The first accepted result wins for its request. A later repeat keeps the
        stored identity even when it asked for a different option, so Telegram,
        voice, and API resolvers all mark the same accepted choice.
        """
        safe_request = str(request_id or "").strip()
        safe_incident = str(incident_id or "").strip()
        safe_choice = str(choice_id or "").strip()
        safe_label = " ".join(str(label or "").replace("\x00", "").splitlines()).strip()[:128]
        safe_source = str(source or "").strip()[:32]
        safe_chat = str(chat_id or "").strip()[:64]
        if not _CHOICE_REQUEST_ID_RE.fullmatch(safe_request) or not _CHOICE_REQUEST_ID_RE.fullmatch(safe_incident):
            raise ValidationError("selection receipt identity is invalid")
        if not _CHOICE_ID_RE.fullmatch(safe_choice) or not safe_label or not safe_source:
            raise ValidationError("selection receipt requires a bounded choice and label")
        if message_id is not None and (not isinstance(message_id, int) or message_id <= 0):
            raise ValidationError("selection receipt message id must be a positive integer")
        with self._lock, self._connection:
            self._audit(safe_incident, "selection_receipt_recorded", actor, {
                "request_id": safe_request, "choice_id": safe_choice, "source": safe_source,
            })
            existing = self._connection.execute(
                "SELECT * FROM selection_receipts WHERE request_id = ?", (safe_request,)
            ).fetchone()
            if existing is None:
                self._connection.execute(
                    "INSERT INTO selection_receipts(request_id, incident_id, choice_id, label, source, actor, chat_id, message_id, created_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (safe_request, safe_incident, safe_choice, safe_label, safe_source, str(actor or "")[:128],
                     safe_chat or None, message_id, time.time()),
                )
                stored = self._connection.execute(
                    "SELECT * FROM selection_receipts WHERE request_id = ?", (safe_request,)
                ).fetchone()
                return {**self._selection_receipt(stored), "accepted": True, "conflict": False}
        stored = self._connection.execute(
            "SELECT * FROM selection_receipts WHERE request_id = ?", (safe_request,)
        ).fetchone()
        return {**self._selection_receipt(stored), "accepted": False, "conflict": stored["choice_id"] != safe_choice}

    def selection_receipt(self, request_id: str) -> dict[str, Any] | None:
        """Read the canonical accepted answer for one request."""
        safe_request = str(request_id or "").strip()
        if not _CHOICE_REQUEST_ID_RE.fullmatch(safe_request):
            raise ValidationError("selection receipt identity is invalid")
        with self._lock:
            row = self._connection.execute(
                "SELECT * FROM selection_receipts WHERE request_id = ?", (safe_request,)
            ).fetchone()
        return self._selection_receipt(row) if row is not None else None

    @staticmethod
    def _selection_receipt(row: sqlite3.Row) -> dict[str, Any]:
        receipt = dict(row)
        receipt["message_id"] = receipt["message_id"] if isinstance(receipt["message_id"], int) else None
        receipt["chat_id"] = str(receipt["chat_id"] or "")
        return receipt

    def selection_receipt_card(self, request_id: str) -> dict[str, Any] | None:
        """Return the Telegram card that owns one canonical selection receipt."""
        receipt = self.selection_receipt(request_id)
        if receipt is None:
            return None
        chat_id, message_id = str(receipt.get("chat_id") or ""), receipt.get("message_id")
        if not chat_id or not isinstance(message_id, int):
            with self._lock:
                row = self._connection.execute(
                    "SELECT telegram_chat_id, telegram_message_id FROM human_requests WHERE request_id = ?",
                    (str(request_id),),
                ).fetchone()
            if row is None:
                return None
            chat_id, message_id = str(row["telegram_chat_id"] or ""), row["telegram_message_id"]
        if not chat_id or not isinstance(message_id, int):
            return None
        return {"chat_id": chat_id, "message_id": message_id, "receipt": receipt}

    def delivery_payload(self, delivery: Mapping[str, Any]) -> dict[str, Any]:
        """Build the safe adapter payload for a previously claimed delivery."""
        incident = self.get_incident(str(delivery["incident_id"]))
        if incident is None:
            raise ValidationError("delivery references missing incident")
        delivery_map = dict(delivery)
        payload = {"delivery": delivery_map, "incident": incident}
        if str(delivery_map.get("channel") or "") == "matrix.call":
            # A Matrix call of a scoped consumer carries the server resolved
            # destination of its policy; the legacy route stays unchanged.
            payload["destination"] = self.incident_matrix_destination(str(incident["id"]))
        identity = self.latest_execution_identity(str(incident["id"]))
        if identity is not None:
            payload["execution_identity"] = identity
        from .incident_story import read as read_story
        payload['story'] = read_story(self._connection, str(incident['id']))
        confirmed_card = self.original_telegram_card(str(incident["id"]))
        choice_presentation = self._latest_choice_event(str(incident["id"]))
        if choice_presentation is not None:
            payload.update(choice_presentation)
            payload['choice_selection'] = self.selection_receipt(choice_presentation['choice_request_id'])
        question = self.incident_human_question(str(incident['id']))
        if question:
            payload['human_question'] = question
        from .incident_card import setting
        if incident.get('native_projection_json') and setting(self, 'telegram_native_progress_enabled'):
            payload['native_progress'] = json.loads(incident['native_projection_json'])
        owner_id = self.telegram_card_owner(str(incident['id']))
        with self._lock:
            members = self._connection.execute('SELECT id,title,state,severity,operator_note FROM incidents WHERE id=? OR telegram_card_owner_id=? ORDER BY created_at',
                                               (owner_id, owner_id)).fetchall()
        payload['group_members'] = [{'id': m['id'], 'title': m['title'], 'state': m['state'],
                                     'severity': m['severity'], 'operator_note': m['operator_note'],
                                    'host_id': (self._health_original_event(m['id']) or {}).get('host_id'),
                                    'session': self.latest_agent_session(m['id'])} for m in members]
        payload['human_questions'] = [question for member in members
                                      if (question := self.incident_human_question(member['id'])) is not None]
        payload['human_questions'].extend(question for member in members
                                          if (question := self.incident_human_choices(member['id'])) is not None)
        target_json = delivery_map.get("target_json")
        incident_model = ""
        if isinstance(target_json, str):
            try:
                target = json.loads(target_json)
            except json.JSONDecodeError:
                target = None
            if isinstance(target, dict):
                payload["target"] = target
                from .weekly_digest import is_digest
                if is_digest(incident.get('id'), incident.get('event_type'), target):
                    payload['weekly_summary'] = target['weekly_summary']
                incident_model = self._delivery_incident_model(target)
                if isinstance(target.get("health_session"), dict) or isinstance(target.get("health_outcome"), dict):
                    confirmed_card = self.original_telegram_card(str(incident["id"]))
                    if confirmed_card is not None and not target.get('owner_question'):
                        target["incident_card"] = confirmed_card
                if isinstance(target.get("health_outcome"), dict):
                    from .incident_story import outcome_text
                    payload["health_outcome"] = {**self._health_value(target["health_outcome"]), **outcome_text(target["health_outcome"])}
                if isinstance(target.get("health_session"), dict):
                    payload["health_session"] = self._health_value(target["health_session"])
        if confirmed_card is not None and not (payload.get('target') or {}).get('owner_question'):
            payload.setdefault("target", {})["incident_card"] = confirmed_card
        card = self.manual_ai_card(str(incident["id"]))
        if card is not None:
            payload["ai_card"] = card
            payload["ai_session"] = self.latest_agent_session(str(incident["id"]))
        if str(incident.get("event_type") or "").startswith("health.") or self.manual_ai_requested(str(incident["id"])):
            if self.health_notification_review_required(str(incident['id'])):
                payload['notification_decision'] = self.health_notification_decision(str(incident['id']))
            payload["ai_session"] = self.latest_agent_session(str(incident["id"]))
            if isinstance(payload.get("health_session"), dict) and isinstance(payload["ai_session"], dict):
                payload["health_session"] = payload["ai_session"]
            if incident["state"] == "resolved":
                payload.pop("health_session", None)
                conclusion = 'resolved' if self.latest_health_event(str(incident['id']), 'health.resolved') else 'recovered'
                phase = self._connection.execute("SELECT payload_json FROM resolution_events WHERE incident_id=? ORDER BY created_at DESC,rowid DESC LIMIT 1", (incident['id'],)).fetchone()
                if phase and json.loads(phase['payload_json']).get('event_type') == 'health.phase_changed':
                    conclusion = 'phase_changed'
                payload["health_outcome"] = {"status": conclusion, "session_url": (payload["ai_session"] or {}).get("session_url", "")}
            original = self._health_original_event(str(incident["id"]))
            if isinstance(original, dict):
                from .source_context import context_for_delivery
                payload["health_context"] = {
                    "source_context": context_for_delivery(original.get('source_context')),
                    "source_id": self._health_text(original.get("source_id") or original.get("producer") or "", 128),
                    "host_id": self._health_text(original.get("host_id") or original.get("plugin") or "", 128),
                    "signal_type": self._health_text(original.get("signal_type") or original.get("event_type") or "", 64),
                    "correlation_id": self._health_text(original.get("correlation_id") or "", 256),
                    "source_fingerprint": self._health_text(original.get("source_fingerprint") or "", 128),
                    "service": self._health_text(original.get("service") or "", 128),
                    "evidence_refs": [self._health_text(ref, 512) for ref in
                                      (original.get("evidence_refs") if isinstance(original.get("evidence_refs"), list) else [])[:16]
                                      if self._health_text(ref, 512)],
                    "trace_refs": [
                        self._health_text(ref, 128)
                        for ref in (original.get("evidence_refs") if isinstance(original.get("evidence_refs"), list) else [])[:10]
                        if self._health_text(ref, 128)
                    ],
                }
            if str(delivery["channel"]) in {"gptadmin.agent:health-diagnosis", "gptadmin.agent:health-remediation"}:
                payload.setdefault("health_context", {})["source_sessions"] = self._health_source_sessions(str(incident["id"]))
                payload["health_context"]["notification_review_required"] = self.health_notification_review_required(str(incident["id"]))
            outcome = payload.get("health_outcome")
            show_plans = not isinstance(outcome, dict) or outcome.get("status") == "plans_ready"
            latest_plans = self.latest_health_event(str(incident["id"]), "health.plans_attached") if show_plans and not isinstance(payload.get("health_session"), dict) else None
            if latest_plans is not None:
                selected_plan_id = self._health_selected_plan(str(incident["id"]))
                if selected_plan_id:
                    selection_payload = self._health_event_payload(str(incident["id"]), HEALTH_UPDATE_EVENT_TYPES["plan_selection"]) or {}
                    payload["health_plan_selection"] = {
                        "plan_id": selected_plan_id,
                        "actor": self._health_text(selection_payload.get("actor") or "", 128),
                    }
                plan_payload = latest_plans["payload"]
                plans = plan_payload.get("plans")
                if isinstance(plans, list):
                    payload["health_plans"] = [
                        {
                            "plan_id": self._health_text(plan.get("plan_id") or plan.get("id") or "", 64),
                            "title": self._health_text(plan.get("title") or "", 128),
                            "summary": self._health_text(plan.get("summary") or "", 256),
                            "step": self._health_text(plan.get("step") or "", 64),
                        }
                        for plan in plans[:4]
                        if isinstance(plan, Mapping)
                    ]
                if isinstance(payload.get("health_context"), dict):
                    context = payload["health_context"]
                    if plan_payload.get("correlation_id"):
                        context["correlation_id"] = self._health_text(plan_payload.get("correlation_id"), 256)
                    trace_refs = list(context.get("trace_refs") or []) if isinstance(context.get("trace_refs"), list) else []
                    for trace_ref in plan_payload.get("trace_refs", []) if isinstance(plan_payload.get("trace_refs"), list) else []:
                        bounded = self._health_text(trace_ref, 128)
                        if bounded and bounded not in trace_refs:
                            trace_refs.append(bounded)
                    orchestration = plan_payload.get("orchestration")
                    if isinstance(orchestration, Mapping):
                        context["orchestration"] = self._health_value(orchestration)
                        for field in ("diagnosis_session_id", "orchestrator_session_id"):
                            bounded = self._health_text(orchestration.get(field), 128)
                            if bounded and bounded not in trace_refs:
                                trace_refs.append(bounded)
                    context["trace_refs"] = trace_refs[:16]
            latest_selection = self.latest_health_event(str(incident["id"]), HEALTH_UPDATE_EVENT_TYPES["plan_selection"])
            if latest_selection is not None:
                selection = latest_selection["payload"]
                execution = selection.get("execution") if isinstance(selection, Mapping) else None
                payload["health_selection"] = {
                    "plan_id": self._health_text(selection.get("plan_id") if isinstance(selection, Mapping) else "", 64),
                    "actor": self._health_text(selection.get("actor") if isinstance(selection, Mapping) else "", 128),
                    "execution": self._health_execution(execution),
                }
                if isinstance(payload.get("health_context"), dict):
                    payload["health_context"]["selection"] = payload["health_selection"]
        if incident_model and str(delivery_map.get("channel") or "") in {"gptadmin.agent:health-diagnosis", "gptadmin.agent:health-remediation"}:
            # The snapshot rides only in the health context of a health agent
            # delivery, which the adapter signs before it crosses the boundary.
            payload.setdefault("health_context", {})["incident_model"] = incident_model
        if str(delivery_map.get("channel") or "") in {"gptadmin.agent:health-diagnosis", "gptadmin.agent:health-remediation"}:
            from .incident_session_policy import read_policy
            payload.setdefault("health_context", {})["incident_session_policy"] = read_policy(self)
            from .incident_skills import read_policy as read_skill_policy
            payload["health_context"]["incident_skill_policy"] = read_skill_policy(self)
            payload["health_context"]["classifier_enabled"] = self.get_runtime_setting('incident_classifier_enabled','1') == '1'
        if (delivery_map.get("channel") == f"gptadmin.agent:{HEALTH_DIAGNOSIS_AGENT_JOB}"
                and "source_check_continuation" not in payload.get("target", {})):
            from .operator_instructions import instruction_for_delivery
            instruction = instruction_for_delivery(self, str(incident["project"]))
            if instruction:
                payload["operator_instruction"] = instruction
        return payload

    def mark_dispatcher_healthy(self) -> None:
        """Record a local worker heartbeat used by public readiness, not liveness."""
        with self._lock:
            self._dispatcher_heartbeat = time.time()

    def get_runtime_setting(self, key: str, default: str | None = None) -> str | None:
        """Read one operator-controlled live setting without restarting the worker."""
        with self._lock:
            row = self._connection.execute("SELECT value FROM runtime_settings WHERE key = ?", (key,)).fetchone()
            return str(row["value"]) if row is not None else default

    def set_runtime_setting(self, key: str, value: str) -> None:
        """Atomically persist one live setting for all current and future workers."""
        if not key or len(key) > 128:
            raise ValidationError("runtime setting key is invalid")
        with self._lock, self._connection:
            self._connection.execute(
                "INSERT INTO runtime_settings(key, value, updated_at) VALUES (?, ?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
                (key, str(value), time.time()),
            )

    @staticmethod
    def _service_delivery_counts(connection: Any) -> dict[str, int]:
        return {row["status"]: int(row["n"]) for row in connection.execute(
            "SELECT status,COUNT(*) AS n FROM deliveries WHERE status IN ('queued','claimed','sending',?,'uncertain') GROUP BY status",
            (RECONCILIATION_PENDING,),
        ).fetchall()}

    def _verify_health_sqlite_identity(self) -> None:
        if self._health_sqlite_identity is None:
            return
        path, device, inode = self._health_sqlite_identity
        info = path.stat()
        if (info.st_dev, info.st_ino) != (device, inode):
            raise ValueError("active SQLite store identity changed")

    def _readonly_service_probe(self) -> tuple[dict[str, int], dict[str, str], dict]:
        """Read the same committed SQLite store when only the writer lock is busy."""
        if self._health_sqlite_identity is None:
            raise ValueError("independent health probe requires an existing SQLite runtime")
        path, _, _ = self._health_sqlite_identity
        # A closed primary connection cannot be rescued by another reader.
        # This property checks connection state without issuing SQL.
        _ = self._connection.in_transaction

        self._verify_health_sqlite_identity()
        deadline = time.monotonic() + 0.25
        with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0.2)) as reader:
            reader.row_factory = sqlite3.Row
            reader.set_progress_handler(lambda: int(time.monotonic() >= deadline), 1000)
            reader.execute("PRAGMA query_only=ON")
            opened = reader.execute("PRAGMA database_list").fetchone()
            if opened is None or Path(opened[2]) != path:
                raise ValueError("active SQLite store path changed")
            counts = self._service_delivery_counts(reader)
            from .call_outcomes import call_health
            voice = call_health(reader)
            self._verify_health_sqlite_identity()
            if time.monotonic() >= deadline:
                raise TimeoutError("SQLite health query deadline exceeded")
        return counts, _store_observation(False, str(path)), voice

    def service_health(self) -> dict[str, Any]:
        """Bounded watchdog probe; historical card audits are not a liveness check.

        Uncertain receipts remain visible and degraded. The separate service_ready
        flag describes storage/dispatcher availability without clearing history.
        Full reconciliation evidence is available from health(), not guessed here.
        """
        storage_ready = False
        active_store = None
        counts = {}
        storage_probe = "unavailable"
        from .call_outcomes import call_health
        from .herder_bans_store import health as herder_bans_health
        voice = {'calls': {}, 'calls_ok': False}
        herder_bans = None
        acquired = self._lock.acquire(timeout=0.25)
        try:
            if acquired:
                self._verify_health_sqlite_identity()
                counts = self._service_delivery_counts(self._connection)
                voice = call_health(self._connection)
                herder_bans = herder_bans_health(self._connection)
                self._verify_health_sqlite_identity()
                if self._store_transport is not None:
                    active_store = _store_observation(True, None)
                else:
                    row = self._connection.execute("PRAGMA database_list").fetchone()
                    active_store = _store_observation(False, str(row[2]))
                storage_ready = True
                storage_probe = "primary"
            elif self._health_sqlite_identity is not None:
                counts, active_store, voice = self._readonly_service_probe()
                storage_ready = True
                storage_probe = "sqlite_readonly"
        except (sqlite3.Error, OSError, ValueError):
            pass
        finally:
            if acquired:
                self._lock.release()
        dispatcher_ready = time.time() - self._dispatcher_heartbeat <= 30
        service_ready = storage_ready and dispatcher_ready
        attention = bool(counts.get(RECONCILIATION_PENDING, 0) or counts.get('uncertain', 0) or counts.get('sending', 0))
        from .phone_line import phone_line_health
        return {
            'schema': 'notify.health.v1', 'service': 'notification-center',
            **voice, 'phone_line': phone_line_health(self),
            'herder_bans': herder_bans,
            'status': 'ok' if service_ready and not attention else 'degraded',
            'service_ready': service_ready, 'storage_ready': storage_ready,
            'dispatcher_ready': dispatcher_ready,
            'writer_lock_busy': not acquired, 'storage_probe': storage_probe,
            'queued_deliveries': counts.get('queued', 0) if storage_ready else None,
            'claimed_deliveries': counts.get('claimed', 0) if storage_ready else None,
            'sending_deliveries': counts.get('sending', 0) if storage_ready else None,
            'active_store': active_store, 'primary_status': 'unknown',
            'uncertain_deliveries': 0 if storage_ready else None,
            'reconciliation_pending_deliveries': (counts.get(RECONCILIATION_PENDING, 0) + counts.get('uncertain', 0)) if storage_ready else None,
            'reconciliation_required': None, 'reconciliation_status': 'not_evaluated',
            'version': _ARTIFACT_VERSION,
        }

    def health(self) -> dict[str, Any]:
        """Probe durable dependencies and return only safe externally visible state."""
        from .call_outcomes import call_health
        voice = {'calls': {}, 'calls_ok': False}
        storage_ready = False
        queued: int | None = None
        sending: int | None = None
        uncertain: int | None = None
        reconciliation_pending: int | None = None
        reconciliation_required: int | None = None
        try:
            with self._lock:
                self._connection.execute("SELECT 1").fetchone()
                queued = self._connection.execute("SELECT COUNT(*) AS count FROM deliveries WHERE status = 'queued'").fetchone()["count"]
                sending = self._connection.execute("SELECT COUNT(*) AS count FROM deliveries WHERE status = 'sending'").fetchone()["count"]
                uncertain = 0
                voice = call_health(self._connection)
                reconciliation_pending = self._connection.execute(
                    "SELECT COUNT(*) AS count FROM deliveries WHERE status = ?",
                    (RECONCILIATION_PENDING,),
                ).fetchone()["count"]
                reconciliation_rows = self._connection.execute(
                    f"""WITH alarm_deliveries AS (SELECT * FROM deliveries WHERE NOT {_SESSION_NOTICE_SQL})
                    SELECT incident_id FROM (
                        SELECT d.incident_id
                        FROM alarm_deliveries d JOIN incidents i ON i.id = d.incident_id
                        WHERE i.event_type LIKE 'health.%' AND (d.channel LIKE 'telegram.%' AND d.channel NOT LIKE '%.call') AND d.status IN ('sending', ?)
                        GROUP BY d.incident_id
                        UNION
                        SELECT d.incident_id
                        FROM alarm_deliveries d JOIN incidents i ON i.id = d.incident_id
                        WHERE i.event_type LIKE 'health.%' AND d.channel = 'telegram.edit' AND d.status IN ('queued', 'claimed', 'sending', ?)
                        GROUP BY d.incident_id
                        UNION
                        SELECT d.incident_id
                        FROM alarm_deliveries d JOIN incidents i ON i.id = d.incident_id
                        WHERE i.event_type LIKE 'health.%' AND (d.channel LIKE 'telegram.%' AND d.channel NOT LIKE '%.call') AND d.status IN ('queued', 'claimed')
                          AND EXISTS (
                              SELECT 1
                              FROM alarm_deliveries sent
                              WHERE sent.incident_id = d.incident_id
                                AND (sent.channel LIKE 'telegram.%' AND sent.channel NOT LIKE '%.call')
                                AND sent.status = 'sent'
                          )
                        UNION
                        SELECT d.incident_id
                        FROM alarm_deliveries d JOIN incidents i ON i.id = d.incident_id
                        WHERE i.event_type LIKE 'health.%' AND (d.channel LIKE 'telegram.%' AND d.channel NOT LIKE '%.call') AND d.status = 'sent'
                        GROUP BY d.incident_id
                        HAVING SUM(CASE WHEN d.channel = 'telegram.edit' AND EXISTS (
                            SELECT 1 FROM alarm_deliveries source
                            WHERE source.id = json_extract(d.target_json, '$.source_delivery_id')
                              AND source.incident_id = d.incident_id AND source.status = 'sent'
                              AND source.channel != 'telegram.edit'
                        ) THEN 0 ELSE 1 END) > 1
                        UNION
                        SELECT d.incident_id
                        FROM alarm_deliveries d JOIN incidents i ON i.id = d.incident_id
                        WHERE i.event_type LIKE 'health.%' AND (d.channel LIKE 'telegram.%' AND d.channel NOT LIKE '%.call') AND d.status = 'sent'
                          AND (
                              json_valid(COALESCE(d.result_json, '{{}}')) = 0
                              OR NOT (
                              COALESCE(CAST(json_extract(d.result_json, '$.message_id') AS INTEGER), 0) > 0
                              AND COALESCE(CAST(json_extract(d.result_json, '$.health_button_count') AS INTEGER), 0) BETWEEN 1 AND 4
                              AND COALESCE(CAST(json_extract(d.result_json, '$.health_signed_callback_count') AS INTEGER), 0) BETWEEN 1 AND 4
                              )
                          )
                          AND NOT EXISTS (
                              SELECT 1 FROM alarm_deliveries edit
                              WHERE edit.incident_id = d.incident_id
                                AND edit.channel = 'telegram.edit'
                                AND edit.status IN ('sent', 'superseded')
                                AND json_valid(COALESCE(edit.result_json, '{{}}')) = 1
                                AND COALESCE(CAST(json_extract(edit.result_json, '$.health_button_count') AS INTEGER), 0) BETWEEN 1 AND 4
                                AND COALESCE(CAST(json_extract(edit.result_json, '$.health_signed_callback_count') AS INTEGER), 0) BETWEEN 1 AND 4
                          )
                        GROUP BY d.incident_id
                    ) AS reconciliation"""
                , (RECONCILIATION_PENDING, RECONCILIATION_PENDING)).fetchall()
                reconciliation_incidents = {
                    str(row["incident_id"])
                    for row in reconciliation_rows
                    if not self.health_incident_is_synthetic(str(row["incident_id"]))
                }
                # The aggregate SQL above covers lifecycle collisions.  A
                # sent card is only safe when its receipt proves the exact
                # latest plan bundle; otherwise re-enabling Health
                # could expose a stale or non-actionable card.
                sent_rows = self._connection.execute(
                    """SELECT d.incident_id, d.id, d.result_json
                       FROM deliveries d JOIN incidents i ON i.id = d.incident_id
                       WHERE i.event_type LIKE 'health.%' AND (d.channel LIKE 'telegram.%' AND d.channel NOT LIKE '%.call') AND d.status = 'sent' AND NOT """ + _SESSION_NOTICE_SQL
                ).fetchall()
                # A legacy card edited in place keeps its original sent
                # receipt (the message identity is history), so its proof lives
                # on the telegram.edit delivery that performed the migration.
                # The aggregate SQL above applies the same rule.
                invalid_sent_incidents: set[str] = set()
                compliant_incidents: set[str] = set()
                for row in sent_rows:
                    incident_id = str(row["incident_id"])
                    if self.health_incident_is_synthetic(incident_id):
                        continue
                    attached_plan_ids = tuple(
                        str(plan.get("plan_id") or plan.get("id") or "").strip()
                        for plan in self.latest_health_plans(incident_id)
                        if isinstance(plan, Mapping) and str(plan.get("plan_id") or plan.get("id") or "").strip()
                    )
                    if self._sent_health_delivery_matches_plans(row, attached_plan_ids):
                        # One proven card carries the current bundle; a legacy
                        # card edited in place keeps its own first receipt.
                        compliant_incidents.add(incident_id)
                    else:
                        invalid_sent_incidents.add(incident_id)
                invalid_sent_incidents -= compliant_incidents
                reconciliation_required = len(
                    set(reconciliation_incidents) | invalid_sent_incidents
                )
                storage_ready = True
        except sqlite3.Error:
            pass
        dispatcher_ready = time.time() - self._dispatcher_heartbeat <= 30
        ready = storage_ready and dispatcher_ready and sending == 0 and reconciliation_pending == 0 and reconciliation_required == 0
        from .phone_line import phone_line_health
        return {
            "schema": "notify.health.v1",
            **voice, "phone_line": phone_line_health(self),
            "service": "notification-center",
            "status": "ok" if ready else "degraded",
            "storage_ready": storage_ready,
            "dispatcher_ready": dispatcher_ready,
            "queued_deliveries": queued,
            "sending_deliveries": sending,
            "uncertain_deliveries": uncertain,
            "reconciliation_pending_deliveries": reconciliation_pending,
            "reconciliation_required": reconciliation_required,
            "version": _ARTIFACT_VERSION,
        }

    @staticmethod
    def _health_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
        """Bound health workflow payloads before they are persisted."""
        from .health_workflow import _bounded_refs, _bounded_summary, _bounded_text, bounded_health_execution, normalize_health_recommendation

        result: dict[str, Any] = {}
        for key, value in payload.items():
            if key in {"step", "progress_fingerprint", "plan_id", "source_id", "verification_id", "observed_state", "selected_plan_id", "selected_by", "event_type", "correlation_id", "actor", "source_state", "harness", "session_id"} and value is not None:
                result[key] = _bounded_text(value, 128)
            elif key == "session_url" and value is not None:
                result[key] = _bounded_text(value, 512)
            elif key in {"title", "summary", "body", "reason"} and value is not None:
                result[key] = _bounded_summary(value)
            elif key in {"evidence_refs", "trace_refs"}:
                result[key] = _bounded_refs(value)
            elif key == "execution":
                try:
                    result[key] = bounded_health_execution(value)
                except ValidationError:
                    result[key] = {}
            elif key == "plans" and isinstance(value, list):
                result[key] = [
                    {
                        "plan_id": _bounded_text(item.get("plan_id"), 64),
                        "title": _bounded_summary(item.get("title")),
                        "summary": _bounded_summary(item.get("summary")),
                        "step": _bounded_text(item.get("step"), 64),
                        "execution": bounded_health_execution(item.get("execution")),
                    }
                    for item in value
                    if isinstance(item, Mapping)
                ]
            elif key == "recommendation" and isinstance(value, Mapping):
                result[key] = normalize_health_recommendation(value) or {}
            elif key == "orchestration" and isinstance(value, Mapping):
                result[key] = {
                    field: _bounded_text(value.get(field), 128)
                    for field in (
                        "diagnosis_session_id",
                        "diagnosis_model",
                        "orchestrator_session_id",
                        "orchestrator_requested_model",
                        "orchestrator_effective_model",
                        "harness",
                    )
                    if value.get(field) is not None
                }
                for field in ("diagnosis_elapsed_ms", "orchestrator_elapsed_ms", "total_elapsed_ms"):
                    try:
                        result[key][field] = max(0, min(86_400_000, int(value.get(field) or 0)))
                    except (TypeError, ValueError):
                        result[key][field] = 0
            elif key == "heartbeat_at":
                result[key] = value
            elif key == "elapsed_ms":
                try:
                    result[key] = max(0, min(86_400_000, int(value)))
                except (TypeError, ValueError):
                    result[key] = 0
            elif value is not None:
                result[key] = _bounded_text(value, 128)
        return result

    def record_health_update(self, incident_id: str, idempotency_key: str, event_type: str, payload: Mapping[str, Any], actor: str | None = None) -> dict[str, Any]:
        """Persist a bounded health workflow update without creating a second incident."""
        if not idempotency_key.strip():
            raise ValidationError("Idempotency-Key is required")
        if self.get_incident(incident_id) is None:
            raise ValidationError("incident not found")
        bounded_payload = self._health_payload(payload)
        payload_json = json.dumps(bounded_payload, ensure_ascii=False, sort_keys=True)
        now = time.time()
        safe_event_type = str(event_type or "").strip()[:128]
        safe_actor = str(actor or "").strip()[:128] or None
        with self._lock, self._connection:
            self._begin_receipt_writer_snapshot()
            self._reject_bound_progress_key(idempotency_key)
            previous = self._connection.execute(
                "SELECT event_id, payload_json FROM events WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            if previous is not None:
                if previous["payload_json"] != payload_json:
                    raise IdempotencyConflict("Idempotency-Key was already used with different health update content")
                return {"event_id": previous["event_id"], "incident_id": incident_id, "idempotent": True, **bounded_payload}
            state = self._connection.execute('SELECT state FROM incidents WHERE id=?', (incident_id,)).fetchone()
            if state and state['state'] == 'discarded':
                raise ValidationError('discarded incident is terminal')
            event_id = f"evt_{uuid.uuid4().hex}"
            self._connection.execute(
                "INSERT INTO events(idempotency_key, event_id, incident_id, payload_json, created_at, event_type, producer, plugin, correlation_id, parent_event_id, parent_incident_id, peer_ip, source_ip, proxy_ip, forwarded_for) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (idempotency_key, event_id, incident_id, payload_json, now, safe_event_type, safe_actor, "health-workflow", bounded_payload.get("correlation_id"), None, None, None, None, None, None),
            )
            self._audit(incident_id, safe_event_type or "health_update", safe_actor, bounded_payload)
            if safe_event_type == "health.plans_attached":
                if not self.health_incident_is_synthetic(incident_id):
                    telegram_rows = self._connection.execute(
                        "SELECT id, channel, delivery_key, status, result_json FROM deliveries WHERE incident_id = ? AND (channel LIKE 'telegram.%' AND channel NOT LIKE '%.call') AND NOT " + _SESSION_NOTICE_SQL + " ORDER BY created_at, rowid",
                        (incident_id,),
                    ).fetchall()
                    attached_plans = bounded_payload.get("plans") if isinstance(bounded_payload.get("plans"), list) else []
                    attached_plan_ids = tuple(
                        str(plan.get("plan_id") or plan.get("id") or "").strip()
                        for plan in attached_plans
                        if isinstance(plan, Mapping)
                    )
                    migration_fingerprint = hashlib.sha256(
                        json.dumps(attached_plans, sort_keys=True, separators=(",", ":")).encode()
                    ).hexdigest()[:12]
                    migration_step = f"health.migration:{migration_fingerprint}"
                    migration_delivery_key = f"{incident_id}:telegram.edit:{migration_step}"
                    for row in telegram_rows:
                        if (
                            str(row["channel"]) == "telegram.edit"
                            and str(row["status"]) == "queued"
                            and str(row["delivery_key"]) != migration_delivery_key
                        ):
                            self._connection.execute(
                                "UPDATE deliveries SET status = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
                                ("superseded by a newer health plan bundle", now, row["id"]),
                            )
                            self._audit(
                                incident_id,
                                "delivery_cancelled",
                                "health-workflow",
                                {"delivery_id": str(row["id"]), "reason": "health.newer_plan_bundle"},
                            )
                    active = [
                        row for row in telegram_rows
                        if str(row["status"]) in {"queued", "claimed", "sending", "sent", "uncertain", RECONCILIATION_PENDING}
                        and not (
                            str(row["channel"]) == "telegram.edit"
                            and str(row["status"]) in {"queued", "uncertain", RECONCILIATION_PENDING}
                            and str(row["delivery_key"]) != migration_delivery_key
                        )
                    ]
                    if active:
                        uncertain_rows = [row for row in active if str(row["status"]) in {"uncertain", RECONCILIATION_PENDING}]
                        sending_rows = [row for row in active if str(row["status"]) == "sending"]
                        sent_rows = [row for row in active if str(row["status"]) == "sent"]
                        sent_rows_are_compliant = bool(attached_plan_ids) and all(
                            self._sent_health_delivery_matches_plans(row, attached_plan_ids)
                            for row in sent_rows
                        )
                        if len(sent_rows) > 1:
                            for duplicate in active:
                                if str(duplicate["status"]) in {"sent", "sending", "uncertain", RECONCILIATION_PENDING}:
                                    continue
                                self._connection.execute(
                                    "UPDATE deliveries SET status = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
                                    ("multiple sent Health cards require message reconciliation", now, duplicate["id"]),
                                )
                                self._audit(
                                    incident_id,
                                    "delivery_cancelled",
                                    "health-workflow",
                                    {"delivery_id": duplicate["id"], "reason": "health.multiple_sent_delivery_reconciliation_required"},
                                )
                            self._audit(
                                incident_id,
                                "health.multiple_sent_delivery_reconciliation_required",
                                "health-workflow",
                                {"sent_delivery_ids": [str(row["id"]) for row in sent_rows]},
                            )
                        elif sent_rows and sending_rows:
                            for duplicate in active:
                                if str(duplicate["status"]) in {"sent", "sending", "uncertain", RECONCILIATION_PENDING}:
                                    continue
                                self._connection.execute(
                                    "UPDATE deliveries SET status = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
                                    ("sent and in-flight Health cards require message reconciliation", now, duplicate["id"]),
                                )
                                self._audit(
                                    incident_id,
                                    "delivery_cancelled",
                                    "health-workflow",
                                    {"delivery_id": duplicate["id"], "reason": "health.sent_and_sending_reconciliation_required"},
                                )
                            self._audit(
                                incident_id,
                                "health.sent_and_sending_reconciliation_required",
                                "health-workflow",
                                {"sent_delivery_ids": [str(row["id"]) for row in sent_rows], "sending_delivery_ids": [str(row["id"]) for row in sending_rows]},
                            )
                        elif uncertain_rows:
                            for duplicate in active:
                                if str(duplicate["status"]) in {"sent", "sending", "uncertain"}:
                                    continue
                                self._connection.execute(
                                    "UPDATE deliveries SET status = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
                                    ("uncertain Telegram send requires reconciliation before plan delivery", now, duplicate["id"]),
                                )
                                self._audit(
                                    incident_id,
                                    "delivery_cancelled",
                                    "health-workflow",
                                    {"delivery_id": duplicate["id"], "reason": "health.uncertain_delivery_reconciliation_required"},
                                )
                            self._audit(
                                incident_id,
                                "health.uncertain_delivery_reconciliation_required",
                                "health-workflow",
                                {"delivery_ids": [str(row["id"]) for row in uncertain_rows]},
                            )
                        elif sending_rows:
                            for duplicate in active:
                                if str(duplicate["status"]) in {"sent", "sending"}:
                                    continue
                                self._connection.execute(
                                    "UPDATE deliveries SET status = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
                                    ("Telegram send is in progress; plan delivery is deferred", now, duplicate["id"]),
                                )
                                self._audit(
                                    incident_id,
                                    "delivery_cancelled",
                                    "health-workflow",
                                    {"delivery_id": duplicate["id"], "reason": "health.send_in_progress"},
                                )
                            self._audit(
                                incident_id,
                                "health.send_in_progress",
                                "health-workflow",
                                {"delivery_ids": [str(row["id"]) for row in sending_rows]},
                            )
                        elif sent_rows and not sent_rows_are_compliant:
                            migration_target = self._health_message_migration_target(sent_rows[0]) if len(sent_rows) == 1 else None
                            if migration_target is not None:
                                existing_edit = next(
                                    (
                                        row for row in active
                                        if str(row["channel"]) == "telegram.edit"
                                        and str(row["status"]) in {"queued", "claimed", "sending"}
                                    ),
                                    None,
                                )
                                for duplicate in active:
                                    if str(duplicate["status"]) == "sent" or (existing_edit is not None and duplicate["id"] == existing_edit["id"]):
                                        continue
                                    self._connection.execute(
                                        "UPDATE deliveries SET status = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
                                        ("legacy health card is being edited in place", now, duplicate["id"]),
                                    )
                                    self._audit(
                                        incident_id,
                                        "delivery_cancelled",
                                        "health-workflow",
                                        {"delivery_id": duplicate["id"], "reason": "health.legacy_card_edit_scheduled"},
                                    )
                                edit_id = existing_edit["id"] if existing_edit is not None else self._schedule_delivery(incident_id, "telegram.edit", migration_step, now, migration_target)
                                if existing_edit is not None and str(existing_edit["status"]) == "queued":
                                    self._connection.execute(
                                        "UPDATE deliveries SET due_at = ?, last_error = NULL, updated_at = ? WHERE id = ?",
                                        (now, now, edit_id),
                                    )
                                self._audit(
                                    incident_id,
                                    "health.legacy_card_edit_scheduled",
                                    "health-workflow",
                                    {"source_delivery_id": str(sent_rows[0]["id"]), "edit_delivery_id": edit_id},
                                )
                            else:
                                for duplicate in active:
                                    if str(duplicate["status"]) == "sent":
                                        continue
                                    self._connection.execute(
                                        "UPDATE deliveries SET status = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
                                        ("legacy health card requires message migration before plan delivery", now, duplicate["id"]),
                                    )
                                    self._audit(
                                        incident_id,
                                        "delivery_cancelled",
                                        "health-workflow",
                                        {"delivery_id": duplicate["id"], "reason": "health.legacy_card_migration_required"},
                                    )
                                self._audit(
                                    incident_id,
                                    "health.legacy_card_migration_required",
                                    "health-workflow",
                                    {"sent_delivery_ids": [str(row["id"]) for row in sent_rows], "plan_ids": list(attached_plan_ids)},
                                )
                        elif sent_rows:
                            for duplicate in active:
                                if str(duplicate["status"]) == "sent":
                                    continue
                                self._connection.execute(
                                    "UPDATE deliveries SET status = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
                                    ("superseded by an already sent health delivery", now, duplicate["id"]),
                                )
                                self._audit(
                                    incident_id,
                                    "delivery_cancelled",
                                    "health-workflow",
                                    {"delivery_id": duplicate["id"], "reason": "health.delivery_already_sent"},
                                )
                        else:
                            non_sent = [row for row in active if str(row["status"]) != "sent"]
                            plan_rows = [row for row in non_sent if str(row["delivery_key"]).endswith(":health.plans")]
                            custom_rows = [row for row in non_sent if str(row["channel"]).startswith("telegram.consumer:")]
                            canonical = (custom_rows or plan_rows or non_sent or active)[0]
                            for duplicate in active:
                                if duplicate["id"] == canonical["id"]:
                                    continue
                                self._connection.execute(
                                    "UPDATE deliveries SET status = 'cancelled', last_error = ?, updated_at = ? WHERE id = ?",
                                    ("superseded by health plan delivery", now, duplicate["id"]),
                                )
                                self._audit(
                                    incident_id,
                                    "delivery_cancelled",
                                    "health-workflow",
                                    {"delivery_id": duplicate["id"], "reason": "health.plans_attached"},
                                )
                            if str(canonical["status"]) == "queued":
                                self._connection.execute(
                                    "UPDATE deliveries SET due_at = ?, last_error = NULL, updated_at = ? WHERE id = ?",
                                    (now, now, canonical["id"]),
                                )
                    else:
                        # A previous activation may have cancelled the stable
                        # plan slot while Health Telegram was disabled.  Keep
                        # the slot identity for history, but make a new
                        # validated three-plan bundle eligible for delivery
                        # again.  Sent/uncertain rows are intentionally not
                        # revived here; those still require message-level
                        # reconciliation.
                        delivery_key = f"{incident_id}:telegram.main:health.plans"
                        existing = self._connection.execute(
                            "SELECT id, status FROM deliveries WHERE delivery_key = ?",
                            (delivery_key,),
                        ).fetchone()
                        if existing is not None and str(existing["status"]) == "cancelled":
                            self._connection.execute(
                                "UPDATE deliveries SET status = 'queued', due_at = ?, claimed_at = NULL, last_error = NULL, updated_at = ? WHERE id = ?",
                                (now, now, existing["id"]),
                            )
                            self._audit(
                                incident_id,
                                "delivery_rescheduled",
                                "health-workflow",
                                {"delivery_id": str(existing["id"]), "reason": "health.plans_attached"},
                            )
                        else:
                            self._schedule_delivery(incident_id, "telegram.main", "health.plans", now)
            return {"event_id": event_id, "incident_id": incident_id, "idempotent": False, **bounded_payload}

    @staticmethod
    def _sent_health_delivery_matches_plans(row: Mapping[str, Any], attached_plan_ids: tuple[str, ...]) -> bool:
        """Prove a sent Health card carried the exact plan set now attached."""
        try:
            result = json.loads(str(row["result_json"] or "{}"))
        except (TypeError, json.JSONDecodeError):
            return False
        if not isinstance(result, Mapping):
            return False
        message_id = result.get("message_id")
        if not isinstance(message_id, int) or message_id <= 0:
            return False
        if not attached_plan_ids:
            return result.get("ai_button_count") == 1 and result.get("ai_signed_callback_count") == 1
        if any(result.get(field) != len(attached_plan_ids)
               for field in ("health_button_count", "health_signed_callback_count")):
            return False
        sent_plan_ids = result.get("health_plan_ids")
        if not isinstance(sent_plan_ids, list):
            return False
        return tuple(str(plan_id).strip() for plan_id in sent_plan_ids) == attached_plan_ids and len(set(attached_plan_ids)) == len(attached_plan_ids)

    @staticmethod
    def _health_message_migration_target(row: Mapping[str, Any]) -> dict[str, Any] | None:
        """Return the persisted Bot API identity needed for an in-place edit."""
        try:
            result = json.loads(str(row["result_json"] or "{}"))
        except (TypeError, json.JSONDecodeError):
            return None
        if not isinstance(result, Mapping):
            return None
        message_id = result.get("message_id")
        chat_id = str(result.get("chat_id") or "").strip()
        if not isinstance(message_id, int) or message_id <= 0 or not chat_id:
            return None
        target = {"chat_id": chat_id, "message_id": message_id, "source_delivery_id": str(row["id"])}
        overflow_document_message_id = result.get("overflow_document_message_id")
        if isinstance(overflow_document_message_id, int) and overflow_document_message_id > 0:
            target["overflow_document_message_id"] = overflow_document_message_id
        return target

    def _health_events(self, incident_id: str, event_type: str | None = None) -> list[dict[str, Any]]:
        """Return bounded health events newest first."""
        query = "SELECT event_id, payload_json, created_at, event_type FROM events WHERE incident_id = ?"
        params: list[Any] = [incident_id]
        if event_type is not None:
            query += " AND event_type = ?"
            params.append(event_type)
        query += " ORDER BY created_at DESC, event_id DESC"
        rows = self._connection.execute(query, params).fetchall()
        result: list[dict[str, Any]] = []
        for row in rows:
            try:
                payload = json.loads(row["payload_json"] or "{}")
            except json.JSONDecodeError:
                payload = {}
            if not isinstance(payload, dict):
                payload = {}
            result.append({"event_id": row["event_id"], "payload": payload, "created_at": row["created_at"], "event_type": row["event_type"]})
        return result

    def latest_health_event(self, incident_id: str, event_type: str) -> dict[str, Any] | None:
        """Return the newest health event payload for one incident and type."""
        events = self._health_events(incident_id, event_type)
        return events[0] if events else None

    def latest_health_plans(self, incident_id: str) -> list[dict[str, Any]]:
        """Return the newest attached plan bundle, or an empty list."""
        latest = self.latest_health_event(incident_id, "health.plans_attached")
        plans = latest["payload"].get("plans") if latest else []
        return [dict(plan) for plan in plans] if isinstance(plans, list) else []

    def latest_health_selection(self, incident_id: str) -> dict[str, Any] | None:
        """Return the newest durable plan selection, if one exists."""
        latest = self.latest_health_event(incident_id, "health.plan_selected")
        return latest["payload"] if latest else None

    def latest_health_progress(self, incident_id: str, plan_id: str | None = None) -> dict[str, Any] | None:
        """Return the newest progress receipt, optionally narrowed to one plan."""
        for event in self._health_events(incident_id, HEALTH_UPDATE_EVENT_TYPES["progress"]):
            payload = event["payload"]
            if plan_id is None or str(payload.get("plan_id") or "") == plan_id:
                return payload
        return None

    def _health_useful_progress_exists(self, incident_id: str, plan_id: str) -> bool:
        """Return true when any durable receipt for the selected plan was useful."""
        for event in self._health_events(incident_id, HEALTH_UPDATE_EVENT_TYPES["progress"]):
            payload = event["payload"]
            if str(payload.get("plan_id") or "") == plan_id and bool(payload.get("useful") or payload.get("useful_progress")):
                return True
        return False

    def latest_health_verification(self, incident_id: str) -> dict[str, Any] | None:
        """Return the newest independent verification receipt, if any."""
        latest = self.latest_health_event(incident_id, HEALTH_UPDATE_EVENT_TYPES["verification"])
        return latest["payload"] if latest else None
