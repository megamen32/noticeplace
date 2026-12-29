"""Retention of noise audit rows: pure policy, batches, kept kinds, off by default."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from notification_center import audit_retention as ar
from notification_center.core import NotificationCenter
from notification_center.retention import REPLAY_GUARD_AUDIT_TYPES

DAY = 86400.0
NOW = 2_000_000_000.0


class PolicyTests(unittest.TestCase):
    def test_noise_older_than_fourteen_days_goes(self) -> None:
        self.assertTrue(ar.disposable("event_ingress", NOW - 15 * DAY, NOW))
        self.assertTrue(ar.disposable("incident_repeated", NOW - 15 * DAY, NOW))

    def test_young_noise_stays(self) -> None:
        self.assertFalse(ar.disposable("event_ingress", NOW - 13 * DAY, NOW))

    def test_history_kinds_stay_at_any_age(self) -> None:
        for kind in ("incident_created", "incident_classification", "incident_terminal_repeated",
                     "telegram_card_deleted", "unknown_future_kind"):
            self.assertFalse(ar.disposable(kind, NOW - 900 * DAY, NOW), kind)

    def test_call_kinds_stay_at_any_age(self) -> None:
        for kind in ("call_chain_expired", "call_rate_limited", "matrix_call_noise", "chain_advance_denied_call"):
            self.assertFalse(ar.disposable(kind, NOW - 900 * DAY, NOW), kind)

    def test_noise_set_never_holds_a_guard_or_a_call(self) -> None:
        self.assertFalse(ar.NOISE_KINDS & set(REPLAY_GUARD_AUDIT_TYPES))
        self.assertFalse([kind for kind in ar.NOISE_KINDS if "call" in kind])

    def test_days_can_grow_but_never_shrink_below_fourteen(self) -> None:
        self.assertEqual(14, ar.settings({}).days)
        self.assertEqual(30, ar.settings({ar.DAYS_KEY: "30"}).days)
        self.assertEqual(14, ar.settings({ar.DAYS_KEY: "3"}).days)
        self.assertEqual(14, ar.settings({ar.DAYS_KEY: "junk"}).days)
        self.assertFalse(ar.disposable("event_ingress", NOW - 20 * DAY, NOW, days=30))

    def test_off_by_default(self) -> None:
        self.assertFalse(ar.settings({}).enabled)
        self.assertFalse(ar.settings({ar.ENABLED_KEY: "0"}).enabled)
        self.assertTrue(ar.settings({ar.ENABLED_KEY: "1"}).enabled)

    def test_batch_is_bounded(self) -> None:
        self.assertEqual(ar.DEFAULT_BATCH, ar.settings({}).batch)
        self.assertEqual(ar.MAX_BATCH, ar.settings({ar.BATCH_KEY: "999999"}).batch)
        self.assertEqual(ar.DEFAULT_BATCH, ar.settings({ar.BATCH_KEY: "0"}).batch)


class StoreTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tempdir = tempfile.TemporaryDirectory()
        path = Path(self.tempdir.name) / "notify.sqlite3"
        NotificationCenter(path, {}, default_quiet_hours=[])._connection.close()
        self.db = sqlite3.connect(path)
        rows = []
        for n in range(120):
            rows.append((f"old_noise_{n}", "inc", "event_ingress", NOW - 20 * DAY))
        for n in range(30):
            rows.append((f"old_repeat_{n}", "inc", "incident_repeated", NOW - 20 * DAY))
        rows += [(f"young_{n}", "inc", "event_ingress", NOW - 2 * DAY) for n in range(10)]
        rows += [(f"call_{n}", "inc", "call_chain_expired", NOW - 90 * DAY) for n in range(5)]
        rows += [(f"created_{n}", "inc", "incident_created", NOW - 90 * DAY) for n in range(5)]
        rows += [(f"guard_{n}", "inc", "telegram_ai_requested", NOW - 90 * DAY) for n in range(5)]
        with self.db:
            self.db.executemany(
                "INSERT INTO audit_events(id,incident_id,type,actor,payload_json,created_at) VALUES(?,?,?,'t','{}',?)",
                rows)

    def tearDown(self) -> None:
        self.db.close()
        self.tempdir.cleanup()

    def enable(self, **extra: str) -> None:
        with self.db:
            for key, value in {ar.ENABLED_KEY: "1", **extra}.items():
                self.db.execute("INSERT INTO runtime_settings(key,value,updated_at) VALUES(?,?,0)", (key, value))

    def kinds(self) -> dict[str, int]:
        return dict(self.db.execute("SELECT type, count(*) FROM audit_events GROUP BY type"))

    def test_nothing_is_deleted_while_off(self) -> None:
        before = self.kinds()
        self.assertEqual(0, ar.delete_batch(self.db, now=NOW))
        self.assertEqual(before, self.kinds())

    def test_counts_per_kind_without_deleting(self) -> None:
        self.assertEqual({"event_ingress": 120, "incident_repeated": 30}, ar.count_per_kind(self.db, now=NOW))
        self.assertEqual(175, sum(self.kinds().values()))

    def test_one_batch_deletes_at_most_the_batch_size(self) -> None:
        self.enable(**{ar.BATCH_KEY: "50"})
        self.assertEqual(50, ar.delete_batch(self.db, now=NOW))
        self.assertEqual(125, sum(self.kinds().values()))

    def test_batches_drain_only_old_noise(self) -> None:
        self.enable(**{ar.BATCH_KEY: "40"})
        sizes = []
        while (deleted := ar.delete_batch(self.db, now=NOW)):
            self.assertFalse(self.db.in_transaction)
            sizes.append(deleted)
        self.assertEqual([40, 40, 40, 30], sizes)
        self.assertEqual({"event_ingress": 10, "call_chain_expired": 5, "incident_created": 5,
                          "telegram_ai_requested": 5}, self.kinds())

    def test_delete_reads_by_index(self) -> None:
        for sql in ar.statements():
            lines = [row[3] for row in self.db.execute("EXPLAIN QUERY PLAN " + sql, ("event_ingress", NOW, 10)[:sql.count("?")])]
            self.assertFalse([line for line in lines if line.startswith("SCAN audit_events")], lines)


if __name__ == "__main__":
    unittest.main()


class MaintenanceTickTests(unittest.TestCase):
    def run_tick(self, enabled: bool) -> dict[str, int]:
        import time
        with tempfile.TemporaryDirectory() as tempdir:
            center = NotificationCenter(Path(tempdir) / "notify.sqlite3", {}, default_quiet_hours=[])
            old = time.time() - 30 * DAY
            with center._connection:
                center._connection.executemany(
                    "INSERT INTO audit_events(id,incident_id,type,actor,payload_json,created_at) VALUES(?,NULL,?,'t','{}',?)",
                    [("noise", "event_ingress", old), ("call", "call_chain_expired", old)])
                if enabled:
                    center._connection.execute(
                        "INSERT INTO runtime_settings(key,value,updated_at) VALUES(?,'1',0)", (ar.ENABLED_KEY,))
            center.run_history_retention_tick()
            kinds = dict(center._connection.execute("SELECT type, count(*) FROM audit_events GROUP BY type"))
            center._connection.close()
            return kinds

    def test_tick_leaves_noise_while_off(self) -> None:
        self.assertEqual(1, self.run_tick(False).get("event_ingress"))

    def test_tick_deletes_old_noise_when_on_and_keeps_calls(self) -> None:
        kinds = self.run_tick(True)
        self.assertNotIn("event_ingress", kinds)
        self.assertEqual(1, kinds.get("call_chain_expired"))
