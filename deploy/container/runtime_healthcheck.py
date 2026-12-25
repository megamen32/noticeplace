"""Check the authenticated, role-specific native readiness without mutation."""
import json
import os
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def ready(role, status, health):
    if (not isinstance(health, dict)
            or health.get("schema") != "notify.health.v1"
            or health.get("service") != "notification-center"
            or health.get("storage_ready") is not True):
        return False
    if role == "api":
        # Intake-only intentionally does not maintain a dispatcher heartbeat.
        # Storage readiness belongs to this process; delivery health does not.
        return ((status == 200 and health.get("status") == "ok")
                or (status == 503 and health.get("status") == "degraded"))
    if role == "combined":
        if (health.get("service_ready") is not True
                or health.get("dispatcher_ready") is not True):
            return False
        if status == 200:
            return health.get("status") == "ok"
        # Historical or in-flight receipts still require attention and leave
        # public /health degraded. They do not invalidate service readiness.
        attention = (health.get("reconciliation_pending_deliveries"),
                     health.get("sending_deliveries"))
        return (status == 503 and health.get("status") == "degraded"
                and any(type(value) is int and value > 0 for value in attention))
    # A passive or unknown role is not ready to receive authoritative traffic.
    return False


def main():
    url = "http://127.0.0.1:" + os.environ.get("NOTIFY_CENTER_PORT", "8091") + "/health"
    request = Request(url, headers={"Authorization": "Bearer " + os.environ["NOTIFY_CENTER_HEALTH_TOKEN"]})
    try:
        response = urlopen(request, timeout=3)
    except HTTPError as error:
        if error.code != 503:
            raise
        response = error
    with response:
        if not ready(os.environ["NOTIFY_CENTER_ROLE"], response.status, json.load(response)):
            raise SystemExit("runtime is not ready for its configured role")


if __name__ == "__main__":
    main()
