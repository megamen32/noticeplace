"""Conservative local lease timing; the server remains the claim authority."""
from __future__ import annotations

import threading
import time


def heartbeat_interval(config):
    return min(config['heartbeat_seconds'], config['lease_seconds'] / 3)


def heartbeat_timeout(config):
    return min(30, config['lease_seconds'] / 3)


class LeaseGuard(threading.Event):
    """Stop local work before the earliest possible expiry of a confirmed lease.

    Renewals extend from the request start (not response receipt). A late or
    failed renewal cannot revive a stopped turn. Initial admission is separate.
    """
    def __init__(self, lease_seconds):
        super().__init__()
        self._timing = threading.Lock()
        self._deadline = None
        self._lease = lease_seconds

    def is_set(self):
        with self._timing:
            if self._deadline is not None and time.monotonic() >= self._deadline:
                self.set()
            return super().is_set()

    def renew(self, started):
        with self._timing:
            now = time.monotonic()
            if (self._deadline is not None and now >= self._deadline) or now >= started + self._lease / 3:
                self.set()
            if super().is_set():
                return False
            deadline = started + self._lease - 1  # stop ahead of earliest possible server expiry
            self._deadline = max(self._deadline or deadline, deadline)
            return True


def confirmed_heartbeat(api, config, *args, guard=None, **kwargs):
    """A 200 received too late is not a fresh local permission to continue."""
    started = time.monotonic()
    status, body = api.heartbeat(*args, **kwargs)
    if status != 200 or time.monotonic() - started >= config['lease_seconds'] / 3:
        if guard is not None:
            guard.set()
        return (0, None) if status == 200 else (status, body)
    if isinstance(guard, LeaseGuard) and not guard.renew(started):
        return 0, None
    return status, body
