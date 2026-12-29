"""Delete old noise rows from audit_events in small batches.

Noise is a fixed list of per-signal kinds (ingress, repeats, suppressions,
denials, reconciliation storms). Everything else stays: incident history
shown in the UI, behavioural guards and every kind about calls. Deleting is
off until runtime_settings holds audit_noise_retention_enabled=1; one batch
runs per maintenance tick, so the tick interval is the pause between batches
and no transaction is long.

Counts per kind, read-only:
    python3 -m notification_center.audit_retention /path/to/notify.sqlite3
"""

from __future__ import annotations

import json
import sqlite3
import sys
import time
from dataclasses import dataclass
from typing import Any, Mapping

DAY = 86400.0
KEEP_DAYS = 14
DEFAULT_BATCH = 500
MAX_BATCH = 2000
ENABLED_KEY = "audit_noise_retention_enabled"
DAYS_KEY = "audit_noise_retention_days"
BATCH_KEY = "audit_noise_retention_batch"
NOISE_KINDS = frozenset({
    "event_ingress",
    "incident_repeated",
    "notification_suppressed",
    "delivery_denied",
    "delivery_reconciliation_pending",
})
_SELECT = "SELECT rowid FROM audit_events WHERE type=? AND created_at<? LIMIT ?"
_DELETE = f"DELETE FROM audit_events WHERE rowid IN ({_SELECT})"
_COUNT = "SELECT count(*) FROM audit_events WHERE type=? AND created_at<?"


@dataclass(frozen=True)
class Settings:
    enabled: bool = False
    days: int = KEEP_DAYS
    batch: int = DEFAULT_BATCH


def _bounded(value: Any, low: int, high: int, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if low <= number <= high else default


def settings(values: Mapping[str, Any]) -> Settings:
    """Pure: runtime_settings values -> retention settings (off by default)."""
    return Settings(
        enabled=str(values.get(ENABLED_KEY, "")).strip() == "1",
        days=_bounded(values.get(DAYS_KEY), KEEP_DAYS, 3650, KEEP_DAYS),
        batch=min(MAX_BATCH, _bounded(values.get(BATCH_KEY), 1, 10**9, DEFAULT_BATCH)),
    )


def is_noise(kind: str) -> bool:
    return kind in NOISE_KINDS and "call" not in kind


def cutoff(now: float, days: int = KEEP_DAYS) -> float:
    return float(now) - max(int(days), KEEP_DAYS) * DAY


def disposable(kind: str, created_at: float, now: float, days: int = KEEP_DAYS) -> bool:
    """Pure: may this audit row be deleted?"""
    return is_noise(kind) and float(created_at) < cutoff(now, days)


def statements() -> tuple[str, ...]:
    return (_SELECT, _COUNT)


def read_settings(connection: Any) -> Settings:
    keys = (ENABLED_KEY, DAYS_KEY, BATCH_KEY)
    rows = connection.execute(
        "SELECT key, value FROM runtime_settings WHERE key IN (?,?,?)", keys).fetchall()
    return settings({str(row[0]): row[1] for row in rows})


def count_per_kind(connection: Any, *, now: float | None = None) -> dict[str, int]:
    """Old noise rows per kind; each count reads the (type, created_at) index."""
    limit = cutoff(time.time() if now is None else now, read_settings(connection).days)
    counts = {kind: int(connection.execute(_COUNT, (kind, limit)).fetchone()[0]) for kind in sorted(NOISE_KINDS)}
    return {kind: count for kind, count in counts.items() if count}


def delete_batch(connection: Any, *, now: float | None = None) -> int:
    """Delete at most one batch of old noise in one short transaction."""
    current = read_settings(connection)
    if not current.enabled:
        return 0
    limit = cutoff(time.time() if now is None else now, current.days)
    left = current.batch
    with connection:
        for kind in sorted(NOISE_KINDS):
            if left <= 0:
                break
            left -= max(0, int(connection.execute(_DELETE, (kind, limit, left)).rowcount))
    return current.batch - left


def main(argv: list[str]) -> int:
    if len(argv) != 1:
        print(__doc__.strip().splitlines()[-1].strip(), file=sys.stderr)
        return 2
    with sqlite3.connect(f"file:{argv[0]}?mode=ro", uri=True) as connection:
        print(json.dumps({"settings": read_settings(connection).__dict__,
                          "old_noise_rows": count_per_kind(connection)}, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
