"""History maintenance in short slices, so that it never holds up a new event.

Every step takes the store lock on its own and gives it back. The size of a
deletion page follows the time the last page took: on a busy disk a page of
fixed size once held the lock for more than five minutes.
"""
import socket
import time
import uuid

SLICE_SECONDS = 0.25
FIRST_BATCH = 20
MAX_BATCH = 1000
STEP_INTERVAL = 60
SLICE_INTERVAL = 5


def next_batch(size: int, seconds: float) -> int:
    """Return the next page size: halve or quarter a slow one, double a quick one."""
    if seconds > 4 * SLICE_SECONDS:
        return max(1, size // 4)
    if seconds > SLICE_SECONDS:
        return max(1, size // 2)
    if seconds < SLICE_SECONDS / 2:
        return min(MAX_BATCH, size * 2)
    return size


class MaintenanceClock:
    """Due times and page size of one process; the worker loop calls ``tick``."""

    def __init__(self) -> None:
        self.holder = socket.gethostname() + ':' + uuid.uuid4().hex
        self.steps_due = 0.0
        self.slice_due = 0.0
        self.batch = FIRST_BATCH
        self.compaction = FIRST_BATCH

    def tick(self, center):
        """Run what is due; return the retention result, or None."""
        now = time.monotonic()
        if now < self.slice_due:
            return None
        self.slice_due = now + SLICE_INTERVAL
        if not center.claim_runtime_lease('history-retention', self.holder, ttl_seconds=90):
            return None
        if now >= self.steps_due:
            self.steps_due = now + STEP_INTERVAL
            self._steps(center)
        return self._slice(center)

    def _steps(self, center) -> None:
        from .audit_retention import delete_batch
        from .history_compaction import compact_event_details
        from .incident_lifecycle import expire_verification_requests
        from .maintenance_expiry import maintain_expiry
        from .retention import RetentionWorker, close_silent_incidents
        from .source_silence import maintain_silent_sources
        db = center._connection
        expire_verification_requests(center, limit=20)
        with center._lock:
            maintain_silent_sources(center)
        with center._lock:
            close_silent_incidents(db, batch_size=100)
        with center._lock:
            cutoff = time.time() - RetentionWorker(db)._effective_days() * 86400
            started = time.monotonic()
            compact_event_details(db, cutoff=cutoff, batch_size=self.compaction)
            self.compaction = next_batch(self.compaction, time.monotonic() - started)
        with center._lock:
            delete_batch(db)  # old noise rows, off by default
        with center._lock:
            maintain_expiry(db, dry_run=False, batch_size=MAX_BATCH)

    def _slice(self, center):
        from .retention import RetentionWorker
        with center._lock:
            started = time.monotonic()
            result = RetentionWorker(center._connection, batch_size=self.batch).run_batch(dry_run=False)
            self.batch = next_batch(self.batch, time.monotonic() - started)
        return result
