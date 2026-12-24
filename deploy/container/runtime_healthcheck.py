"""Check native HTTP storage readiness without mutating the application."""
import json
import os
from urllib.request import Request, urlopen

url = "http://127.0.0.1:" + os.environ.get("NOTIFY_CENTER_PORT", "8091") + "/health"
request = Request(url, headers={"Authorization": "Bearer " + os.environ["NOTIFY_CENTER_HEALTH_TOKEN"]})
with urlopen(request, timeout=3) as response:
    assert response.status == 200
    health = json.load(response)
    assert health.get("storage_ready") is True
