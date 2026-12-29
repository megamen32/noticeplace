"""Pure policy for bounded query-only delivery reconciliation."""

RECONCILIATION_TTL_SECONDS = 24 * 60 * 60
RECONCILIATION_DELAYS = (5, 30, 5 * 60, 60 * 60)


def reconciliation_decision(created_at: float, now: float, checks: int) -> tuple[bool, int]:
    """Return (should_query, seconds_to_next_query); never authorize a resend."""
    if now - created_at >= RECONCILIATION_TTL_SECONDS:
        return False, 0
    checks = max(0, checks)
    delay = RECONCILIATION_DELAYS[min(checks, len(RECONCILIATION_DELAYS) - 1)]
    return checks == 0 or now >= created_at + sum(
        RECONCILIATION_DELAYS[min(i, len(RECONCILIATION_DELAYS) - 1)]
        for i in range(checks)
    ), delay
