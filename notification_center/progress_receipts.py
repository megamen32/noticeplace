"""Private, versioned storage contract for future new-write progress receipts.

This module contains only private schema and exact receipt storage operations.
The authenticated caller owns admission and the transaction.
"""
from __future__ import annotations

import sqlite3
import hashlib
import json
from typing import NamedTuple

TABLE = "health_progress_receipts_v1"
_COLUMNS = (
    "idempotency_key",
    "event_id",
    "incident_id",
    "project",
    "principal_kind",
    "principal_id",
    "incident_role",
    "request_sha256",
)
_CREATE = f"""CREATE TABLE IF NOT EXISTS {TABLE} (
    idempotency_key TEXT NOT NULL PRIMARY KEY,
    event_id TEXT NOT NULL,
    incident_id TEXT NOT NULL,
    project TEXT NOT NULL,
    principal_kind TEXT NOT NULL,
    principal_id TEXT NOT NULL,
    incident_role TEXT NOT NULL,
    request_sha256 TEXT NOT NULL
)"""


def schema_ready(connection) -> bool:
    """Check the exact table shape without changing an existing store."""
    named = connection.execute(
        "SELECT type,sql FROM sqlite_master WHERE name=?", (TABLE,)
    ).fetchone()
    if named is None or named[0] != "table" or not isinstance(named[1], str):
        return False
    # SQLite stores CREATE TABLE without IF NOT EXISTS. Accept whitespace
    # differences, not extra constraints, hidden columns or other DDL shapes.
    expected_sql = _CREATE.replace(" IF NOT EXISTS", "", 1)
    if named[1].split() != expected_sql.split():
        return False
    rows = connection.execute(f"PRAGMA table_info({TABLE})").fetchall()
    expected = [(index, name, "TEXT", 1, None, int(index == 0))
                for index, name in enumerate(_COLUMNS)]
    actual = [(row[0], row[1], str(row[2]).upper(), row[3], row[4], row[5])
              for row in rows]
    if actual != expected:
        return False
    # The table's SQL does not include separately installed indexes or
    # triggers. Only the implicit index of the exact primary key is valid.
    attached = connection.execute(
        "SELECT type,name,sql FROM sqlite_master WHERE tbl_name=? "
        "AND type IN ('index','trigger') ORDER BY type,name", (TABLE,)
    ).fetchall()
    return [(row[0], row[1], row[2]) for row in attached] == [
        ("index", f"sqlite_autoindex_{TABLE}_1", None)
    ]


def require_schema(connection) -> None:
    """Fail closed for a caller requiring the new schema, including old stores."""
    if not schema_ready(connection):
        raise sqlite3.OperationalError("progress receipt schema is unavailable or incompatible")


def install_if_missing(connection) -> bool:
    """Normal bootstrap leaves an incompatible existing feature schema untouched."""
    named = connection.execute(
        "SELECT type FROM sqlite_master WHERE name=?", (TABLE,)
    ).fetchone()
    if named is None:
        connection.execute(_CREATE)
        require_schema(connection)
        return True
    return schema_ready(connection)


def initialize(connection) -> None:
    """Strict explicit migration; never rewrite or populate existing tables."""
    install_if_missing(connection)
    require_schema(connection)


class Binding(NamedTuple):
    incident_id: str
    project: str
    principal_kind: str
    principal_id: str
    incident_role: str
    request_sha256: str


def stable_principal(scope, *, configured: bool):
    """Use only the explicit configured identity or the DB-resolved consumer."""
    identity = scope.get("principal_id" if configured else "consumer_id")
    role = scope.get("incident_role", "")
    if not isinstance(identity, str) or not identity.strip() or not isinstance(role, str):
        return None
    return ("configured" if configured else "consumer", identity, role)


def commitment(plan, step, refs, fingerprint, heartbeat, actor) -> str:
    material = json.dumps([plan, step, refs, fingerprint, bool(heartbeat), actor],
                          ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(material.encode()).hexdigest()


MARKER = "progress_receipt_version"
VERSION = "v1"


def marker_available(connection) -> bool:
    """An old store lacks the column; an unexpected existing shape is unsafe."""
    matches = [row for row in connection.execute("PRAGMA table_info(events)").fetchall() if row[1] == MARKER]
    if not matches:
        return False
    if len(matches) != 1 or tuple(matches[0][index] for index in range(2, 6)) != ("TEXT", 0, None, 0):
        raise sqlite3.OperationalError("progress receipt event marker is incompatible")
    return True


def initialize_marker(connection) -> None:
    if not marker_available(connection):
        connection.execute(f"ALTER TABLE events ADD COLUMN {MARKER} TEXT")
    if not marker_available(connection):
        raise sqlite3.OperationalError("progress receipt event marker is unavailable")


def install_marker_if_missing(connection) -> bool:
    """Skip an incompatible marker during ordinary bootstrap, not admission."""
    matches = [row for row in connection.execute("PRAGMA table_info(events)").fetchall()
               if row[1] == MARKER]
    if matches:
        return len(matches) == 1 and tuple(matches[0][index] for index in range(2, 6)) == ("TEXT", 0, None, 0)
    initialize_marker(connection)
    return True


def require_binding_schema(connection) -> None:
    require_schema(connection)
    if not marker_available(connection):
        raise sqlite3.OperationalError("progress receipt event marker is unavailable")


def event_marker(connection, key: str):
    if not marker_available(connection):
        return None
    row = connection.execute(f"SELECT {MARKER} FROM events WHERE idempotency_key=?", (key,)).fetchone()
    return row[0] if row is not None else None


def bound_key_exists(connection, key: str) -> bool:
    """Protect bound/orphaned keys; old schema absence needs no failing SQL."""
    if event_marker(connection, key) is not None:
        return True
    row = connection.execute("SELECT type FROM sqlite_master WHERE name=?", (TABLE,)).fetchone()
    if row is None:
        return False
    if row[0] != "table":
        raise sqlite3.OperationalError("progress receipt schema is incompatible")
    # An incompatible table may still prove the exact legacy key is absent,
    # but never assume that a missing/malformed key column means no receipt.
    key_columns = [column for column in connection.execute(f"PRAGMA table_info({TABLE})").fetchall()
                   if column[1] == "idempotency_key"]
    if (len(key_columns) != 1 or str(key_columns[0][2]).upper() != "TEXT"
            or key_columns[0][4] is not None or key_columns[0][5] != 1):
        raise sqlite3.OperationalError("progress receipt key schema is incompatible")
    return connection.execute(
        f"SELECT 1 FROM {TABLE} WHERE idempotency_key IN (?,CAST(? AS BLOB))", (key, key)
    ).fetchone() is not None


def blob_equivalent_exists(connection, key: str) -> bool:
    """A same-byte BLOB key is corrupt evidence, never a readable receipt."""
    # A cast of the parameter keeps the indexed key column untouched, and
    # sends ordinary text over the SQLite/Mesh transport (not a binary value).
    return connection.execute(
        f"SELECT 1 FROM {TABLE} WHERE idempotency_key=CAST(? AS BLOB)", (key,)
    ).fetchone() is not None


def lookup(connection, key: str):
    """Caller must already have verified the schema and authorization."""
    return connection.execute(
        f"SELECT event_id,incident_id,project,principal_kind,principal_id,incident_role,request_sha256 "
        f"FROM {TABLE} WHERE idempotency_key=?", (key,)
    ).fetchone()


def insert(connection, key: str, event_id: str, binding: Binding) -> None:
    """Insert a new receipt in the caller's event/audit transaction."""
    changed = connection.execute(
        f"UPDATE events SET {MARKER}=? WHERE idempotency_key=? AND event_id=? AND {MARKER} IS NULL",
        (VERSION, key, event_id),
    )
    if changed.rowcount != 1:
        raise sqlite3.OperationalError("progress receipt event marker was not recorded")
    connection.execute(
        f"INSERT INTO {TABLE}(idempotency_key,event_id,incident_id,project,principal_kind,"
        "principal_id,incident_role,request_sha256) VALUES(?,?,?,?,?,?,?,?)",
        (key, event_id, *binding),
    )
