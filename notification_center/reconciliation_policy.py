"""Pure policy for bounded query-only delivery reconciliation."""

RECONCILIATION_TTL_SECONDS = 24 * 60 * 60
RECONCILIATION_DELAYS = (5, 30, 5 * 60, 60 * 60)
# A running agent job is learned by reading it; its result must not wait an hour.
AGENT_JOB_DELAYS = (5,)


def delays_for_channel(channel: str) -> tuple[int, ...]:
    return AGENT_JOB_DELAYS if str(channel).startswith('gptadmin.agent:') else RECONCILIATION_DELAYS


def reconciliation_decision(created_at: float, now: float, checks: int,
                            delays: tuple[int, ...] = RECONCILIATION_DELAYS) -> tuple[bool, int]:
    """Return (should_query, seconds_to_next_query); never authorize a resend."""
    if now - created_at >= RECONCILIATION_TTL_SECONDS:
        return False, 0
    checks = max(0, checks)
    delay = delays[min(checks, len(delays) - 1)]
    return checks == 0 or now >= created_at + sum(
        delays[min(i, len(delays) - 1)]
        for i in range(checks)
    ), delay
