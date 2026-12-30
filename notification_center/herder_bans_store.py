"""Effects of the copy of herder's bans: one dated row, and the calls that keep and read it.

The decisions live in herder_bans.py. Here the row changes: every call of the
pulled repair worker may carry herder's live list, and each refresh dates the
copy anew. Nothing here needs herder: without a copy the row is simply absent.
"""
from __future__ import annotations

import json
import sqlite3
import sys
import time
from pathlib import Path
from typing import Any, Mapping

from . import herder_bans as rule

SCHEMA = '''CREATE TABLE IF NOT EXISTS herder_bans_copy (
    id INTEGER PRIMARY KEY CHECK (id = 1), view_json TEXT NOT NULL, source TEXT NOT NULL,
    fetched_at REAL NOT NULL)'''


def current(db) -> dict[str, Any] | None:
    """The last copy with its date, or None: nothing was ever kept."""
    row = db.execute('SELECT view_json, source, fetched_at FROM herder_bans_copy WHERE id=1').fetchone()
    if row is None:
        return None
    return {'view': json.loads(row['view_json']), 'source': row['source'], 'fetched_at': row['fetched_at']}


def _kept(db) -> dict[str, Any] | None:
    try:
        return current(db)
    except sqlite3.Error:
        return None  # no table yet: nobody ever sent a list


def load(center) -> dict[str, Any] | None:
    with center._lock, center._connection:
        return current(center._connection)


def save(center, view: Mapping[str, Any], source: str, now: float | None = None) -> None:
    """Keep herder's live list as the copy, dated now."""
    now = time.time() if now is None else now
    with center._lock, center._connection:
        center._connection.execute(SCHEMA)
        center._connection.execute('''INSERT INTO herder_bans_copy VALUES (1,?,?,?)
            ON CONFLICT(id) DO UPDATE SET view_json=excluded.view_json, source=excluded.source, fetched_at=excluded.fetched_at''',
            (json.dumps(view, sort_keys=True, ensure_ascii=False), source, now))


def keep(center, body: Mapping[str, Any], source: str, now: float | None = None) -> bool:
    """A call that carries herder's live list refreshes the copy; an empty or malformed list changes nothing."""
    view = rule.normalize(body.get('bans'))
    if view is None:
        return False
    save(center, view, source, now)
    return True


def brief(db, project: str, now: float | None = None) -> dict[str, Any]:
    """What a job carries back (the caller holds the center lock, or the schema)."""
    return rule.brief(current(db), project, now)


def health(db, now: float | None = None) -> dict[str, Any]:
    """What /health shows of the copy: its date and every project with a rule. Never a status of its own."""
    copy = _kept(db)
    if copy is None:
        return {'copy': False}
    rules = copy['view']['projects']
    return {'copy': True, **rule.dated(copy, now),
            'projects': {topic: {key: found[key] for key in rule.RULES if found[key]}
                         for topic, found in sorted(rules.items()) if any(found[key] for key in rule.RULES)}}


def _shown(copy, now: float | None = None) -> dict[str, Any]:
    return {'copy': False} if copy is None else {'copy': True, **rule.dated(copy, now), 'view': copy['view']}


def _open(path: str):
    """The store as it is, to read only: a mesh store through its socket, a file as a file."""
    if path.startswith('mesh:'):
        from .mesh_store import connect
        return connect(path, readonly=True)
    db = sqlite3.connect(Path(path).resolve().as_uri() + '?mode=ro', uri=True)
    db.row_factory = sqlite3.Row
    return db


def main(argv=None) -> int:
    """Show the dated copy; with --worker-models keep that file as the copy by hand."""
    import argparse
    import os
    parser = argparse.ArgumentParser(description="Show Notice Place's copy of herder's bans, "
                                                 "or refresh it from herder's worker-models file.")
    parser.add_argument('--worker-models', metavar='FILE', help="herder's worker-models.json to keep as the copy; '-' reads stdin")
    args = parser.parse_args(argv)
    path = os.environ.get('NOTIFY_CENTER_DB', './var/notify-center.sqlite3')
    if not args.worker_models:
        db = _open(path)
        try:
            copy = _kept(db)
        finally:
            db.close()
    else:
        view = rule.normalize(json.load(sys.stdin if args.worker_models == '-' else open(args.worker_models)))
        if view is None:
            print(json.dumps({'copy': False, 'reason': 'the file holds no list; the copy is unchanged'}))
            return 1
        from .core import NotificationCenter
        center = NotificationCenter(path, {})
        save(center, view, 'cli')
        copy = load(center)
    print(json.dumps(_shown(copy), sort_keys=True, indent=1))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
