"""The owner takes a thing off watch: its incident ends, and nothing claims that it recovered."""
from __future__ import annotations

import argparse
import json
import os
import threading
from typing import Any, Mapping

NOTE = 'Снято с наблюдения по решению владельца'


def is_off_watch(incident: Mapping[str, Any]) -> bool:
    return incident.get('state') == 'resolved' and incident.get('operator_note') == NOTE


def close(center: Any, incident_id: str, actor: str) -> dict[str, Any]:
    """End one incident on the owner's word; the health gate guards claims of recovery, and this is none."""
    from .core import ValidationError
    if not actor.startswith('owner:'):
        raise ValidationError('only the owner takes a thing off watch')
    with center._lock, center._connection:
        incident = center.get_incident(incident_id)
        if incident is None:
            raise ValidationError('incident not found')
        if incident['state'] in ('resolved', 'discarded', 'closed_silent'):
            return incident
        center._connection.execute('UPDATE incidents SET operator_note=? WHERE id=?', (NOTE, incident_id))
        center._audit(incident_id, 'incident_off_watch', actor, {})
        center._transition(incident_id, 'resolved', actor)
        return center.get_incident(incident_id) or {}


def main() -> None:
    import sqlite3

    from .core import NotificationCenter
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--incident', required=True)
    parser.add_argument('--actor', required=True, help='owner:<where the owner said it>')
    args = parser.parse_args()
    # Beside the running service: no second start-up of the whole centre.
    center = NotificationCenter.__new__(NotificationCenter)
    center._lock = threading.RLock()
    center._connection = sqlite3.connect(os.environ['NOTIFY_CENTER_DB'], timeout=30, cached_statements=0)
    center._connection.row_factory = sqlite3.Row
    print(json.dumps({k: close(center, args.incident, args.actor).get(k) for k in ('id', 'state', 'operator_note')},
                     ensure_ascii=False))


if __name__ == '__main__':
    main()
