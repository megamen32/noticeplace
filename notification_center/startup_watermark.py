"""Start-up backfills read only events appended since the previous start.

A backfill over the events history is idempotent, so the last events row it
has already seen is remembered in runtime_settings by its idempotency key.
The next start reads rows above that row instead of the whole table. A key
that no longer resolves (rebuilt table, lost row) means a full read again,
which is the old, always-correct behaviour.
"""

from __future__ import annotations

import time
from typing import Any

PREFIX = "startup_watermark:"


def window(connection: Any, name: str) -> tuple[int, int]:
    """Return (after, through): the events rowid range this start must read."""
    through = int(connection.execute("SELECT COALESCE(max(rowid),0) FROM events").fetchone()[0])
    mark = connection.execute("SELECT value FROM runtime_settings WHERE key=?", (PREFIX + name,)).fetchone()
    seen = None if mark is None else connection.execute(
        "SELECT rowid FROM events WHERE idempotency_key=?", (str(mark[0]),)).fetchone()
    after = int(seen[0]) if seen is not None else 0
    return min(after, through), through


def advance(connection: Any, name: str, through: int) -> None:
    row = connection.execute("SELECT idempotency_key FROM events WHERE rowid=?", (int(through),)).fetchone()
    if row is None:
        return
    connection.execute(
        "INSERT INTO runtime_settings(key,value,updated_at) VALUES(?,?,?) "
        "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
        (PREFIX + name, str(row[0]), time.time()))
