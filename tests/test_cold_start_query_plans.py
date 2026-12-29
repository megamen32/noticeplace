"""Cold start must not walk audit history on a large store.

A synthetic store of the live shape (300k audit rows) is opened the way the
runtime opens it; every SQL statement of the start, /health, the first event,
the first claims and the first maintenance tick is captured, its query plan is
checked and its SQLite VM work is bounded.
"""

from __future__ import annotations

import re
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import synthetic_store
from notification_center.core import NotificationCenter

AUDIT_ROWS = 300_000
# A walk over the audit table costs tens of millions of VM steps; a keyed
# lookup of a page of rows costs a few hundred thousand at most.
STEP_BUDGET = 300_000
EVENT = {"schema": "notify.event.v1", "project": "hermes", "recipient": "me", "kind": "incident",
         "severity": "emergency", "title": "Gateway unavailable", "body": "three checks failed",
         "dedup_key": "cold-start:1"}
BIG_TABLES = ("audit_events", "events", "deliveries")


class Recorder:
    """Attribute SQLite VM steps to the statement that was running."""

    def __init__(self) -> None:
        self.phase = "open"
        self.statements: list[list] = []

    def trace(self, sql: str) -> None:
        self.statements.append([self.phase, sql, 0])

    def progress(self) -> int:
        if self.statements:
            self.statements[-1][2] += 1000
        return 0

    def attach(self, connection: sqlite3.Connection) -> None:
        connection.set_trace_callback(self.trace)
        connection.set_progress_handler(self.progress, 1000)


def plan(database: Path, sql: str) -> list[str]:
    with sqlite3.connect(database) as reader:
        try:
            return [str(row[3]) for row in reader.execute("EXPLAIN QUERY PLAN " + sql)]
        except sqlite3.Error:
            return []


def aliases(sql: str, table: str) -> set[str]:
    names = {table}
    for match in re.finditer(rf"\b{table}\s+(?:AS\s+)?([A-Za-z_]\w*)", sql, re.I):
        if match.group(1).upper() not in {"WHERE", "SET", "VALUES", "ON", "JOIN", "ORDER", "GROUP", "LIMIT", "NOT", "INDEXED"}:
            names.add(match.group(1))
    return names


def scans(database: Path, sql: str) -> list[str]:
    """Plan lines that read a whole big table or a whole index of it."""
    lines = plan(database, sql)
    found = []
    for table in BIG_TABLES:
        if not re.search(rf"\b{table}\b", sql):
            continue
        for name in aliases(sql, table):
            found += [line for line in lines if re.match(rf"SCAN {re.escape(name)}\b", line)]
    return found


class ColdStartQueryPlanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.tempdir = tempfile.TemporaryDirectory()
        cls.database = synthetic_store.build(Path(cls.tempdir.name) / "notify.sqlite3",
                                             audit_rows=AUDIT_ROWS)
        with sqlite3.connect(cls.database) as reader:
            cls.audit_count = reader.execute("SELECT count(*) FROM audit_events").fetchone()[0]
        cls.recorder = Recorder()
        real_connect = sqlite3.connect

        def connect(*args, **kwargs):
            connection = real_connect(*args, **kwargs)
            cls.recorder.attach(connection)
            return connection

        with mock.patch("sqlite3.connect", connect):
            center = NotificationCenter(cls.database, synthetic_store.TOKENS, default_quiet_hours=[],
                                        require_existing_store=True)
            cls.recorder.phase = "health"
            cls.health = center.service_health()
            cls.recorder.phase = "first_event"
            cls.created = center.create_event("producer", "cold-start-1", EVENT)
            cls.recorder.phase = "first_claim"
            for group in ("message", "call", "agent"):
                center.claim_due_deliveries(channel_group=group)
            cls.recorder.phase = "maintenance_tick"
            center.run_history_retention_tick()
        center._connection.close()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tempdir.cleanup()

    def test_store_has_the_large_shape(self) -> None:
        self.assertGreaterEqual(self.audit_count, AUDIT_ROWS)
        self.assertTrue(self.health["storage_ready"])
        self.assertTrue(self.created["incident_id"])

    def test_every_phase_ran_sql(self) -> None:
        phases = {phase for phase, _, _ in self.recorder.statements}
        self.assertTrue({"open", "health", "first_event", "first_claim", "maintenance_tick"} <= phases)

    def test_no_phase_scans_a_big_table(self) -> None:
        bad = []
        for phase, sql, _ in self.recorder.statements:
            found = scans(self.database, sql)
            if found:
                bad.append((phase, found, " ".join(sql.split())[:200]))
        self.assertEqual([], bad)

    def test_audit_events_never_scanned(self) -> None:
        touched = [(phase, sql) for phase, sql, _ in self.recorder.statements if "audit_events" in sql]
        self.assertTrue(touched)
        for phase, sql in touched:
            lines = plan(self.database, sql)
            names = aliases(sql, "audit_events")
            self.assertFalse([line for line in lines for name in names if re.match(rf"SCAN {name}\b", line)],
                             (phase, sql[:200], lines))

    def test_no_statement_walks_history(self) -> None:
        heavy = [(phase, steps, " ".join(sql.split())[:200])
                 for phase, sql, steps in self.recorder.statements if steps > STEP_BUDGET]
        self.assertEqual([], heavy)


if __name__ == "__main__":
    unittest.main()
