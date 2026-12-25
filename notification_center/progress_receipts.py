"""Private, versioned storage contract for future new-write progress receipts.

This module installs and verifies only the schema. It does not expose a route,
read historical events, bind identities, or activate receipt processing.
"""
from __future__ import annotations

import sqlite3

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


def initialize(connection) -> None:
    """Install only a missing table; caller owns the transaction.

    A conflicting existing schema is never dropped, rewritten, or populated.
    """
    named = connection.execute(
        "SELECT type FROM sqlite_master WHERE name=?", (TABLE,)
    ).fetchone()
    if named is None:
        connection.execute(_CREATE)
    require_schema(connection)
