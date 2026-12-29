import sqlite3


def test_owner_week_projects_whole_week_aggregates():
    from notification_center.open_incidents import owner_week
    week = owner_week({'resolved': (3, 120.0), 'unrepaired': (2, ['База 2', 'Сеть']),
                       'causes': [dict(title='База 1', created_at=1, updated_at=5, occurrences=1),
                                  dict(title='База 2', created_at=2, updated_at=6, occurrences=1)]})
    assert week['repeated'][0]['count'] == 2
    assert (week['resolved_count'], week['average_repair_minutes']) == (3, 2.0)
    assert (week['unrepaired_count'], week['unrepaired']) == (2, ['База 2', 'Сеть'])
    assert owner_week({'resolved': (0, None), 'unrepaired': (0, []), 'causes': []})['average_repair_minutes'] is None


def test_unique_critical_is_not_folded():
    view = project_open_incidents([dict(state='open', severity='critical', title='Сеть')])
    assert view['folded_count'] == 0
    assert project_open_incidents([dict(state='open', title='Сеть', occurrences=4)])['repeated'][0]['count'] == 4

from notification_center.open_incidents import incident_end, project_open_incidents
from notification_center.retention import close_silent_incidents


def test_silence_closes_old_incident_but_never_emergency_or_running_agent():
    old = {"state": "open", "severity": "critical", "updated_at": 10, "kind": "incident"}
    assert incident_end(old, now=10 + 14 * 86400) == "затихло"
    assert incident_end({**old, "severity": "emergency"}, now=10 + 14 * 86400) == "затихло"
    assert incident_end({**old, "agent_running": True}, now=10 + 14 * 86400) is None


def test_one_time_notice_expires_and_healthy_closes_immediately():
    notice = {"state": "open", "severity": "notice", "updated_at": 10, "kind": "notice"}
    assert incident_end(notice, now=10 + 86400) == "затихло"
    assert incident_end(notice, now=10 + 86400 - 1) is None
    assert incident_end({**notice, "source_health": "healthy"}, now=10) == "resolved"


def test_dashboard_groups_similar_open_incidents_without_losing_timeline():
    rows = [
        {"id": "1", "state": "open", "severity": "critical", "title": "DB down on node-a", "created_at": 10, "updated_at": 20},
        {"id": "2", "state": "open", "severity": "important", "title": "DB down on node-b", "created_at": 12, "updated_at": 30},
        {"id": "3", "state": "open", "severity": "notice", "title": "One message", "created_at": 15, "updated_at": 15},
    ]
    view = project_open_incidents(rows)
    assert view["broken"][0]["id"] == "1"
    assert view["repeated"][0]["count"] == 2
    assert view["repeated"][0]["first_at"] == 10
    assert view["repeated"][0]["last_at"] == 30
    assert view["folded_count"] == 1


def test_closure_is_bounded_and_does_not_touch_delivery_rows():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
      CREATE TABLE incidents(id TEXT,kind TEXT,severity TEXT,state TEXT,created_at REAL,updated_at REAL,project TEXT,resolved_at REAL,event_type TEXT,last_signal_at REAL);
      CREATE TABLE incident_lifecycle(incident_id TEXT,attempt_state TEXT,session_id TEXT);
      CREATE TABLE runtime_settings(key TEXT PRIMARY KEY,value TEXT,updated_at REAL);
      CREATE TABLE deliveries(id TEXT,incident_id TEXT,channel TEXT,status TEXT,created_at REAL,updated_at REAL,last_error TEXT);
      INSERT INTO deliveries(id) VALUES ('preserve-me');
    """)
    db.executemany("INSERT INTO incidents VALUES (?,?,?,?,?,?,?,NULL,NULL,NULL)",
                   ((str(i), "incident", "emergency" if i < 10 else "critical", "open", 1, 1, "demo")
                    for i in range(30000)))
    db.execute("INSERT INTO incident_lifecycle VALUES ('10','running','session-10')")
    assert close_silent_incidents(db, now=1 + 15 * 86400, batch_size=100) <= 100
    assert db.execute("SELECT count(*) FROM incidents WHERE state='closed_silent'").fetchone()[0] == 99
    assert db.execute("SELECT count(*) FROM deliveries").fetchone()[0] == 1
    for _ in range(299):
        close_silent_incidents(db, now=1 + 15 * 86400, batch_size=100)
    assert db.execute("SELECT count(*) FROM incidents WHERE state='open'").fetchone()[0] == 1


def test_one_time_notice_matches_whole_name_parts_and_never_critical():
    from notification_center.open_incidents import is_one_time_notice
    assert is_one_time_notice('user.ban', 'notice')
    assert is_one_time_notice('daily-report', 'important')
    assert is_one_time_notice('chat:message', 'info')
    assert is_one_time_notice('Weekly_Notice', 'notice')
    assert not is_one_time_notice('urban.traffic', 'notice')
    assert not is_one_time_notice('message_delivery_failed', 'important')
    assert not is_one_time_notice('reporting_lag', 'notice')
    assert not is_one_time_notice('user.ban', 'critical')
    assert not is_one_time_notice('daily-report', 'emergency')
    assert not is_one_time_notice('', 'notice')


def test_old_critical_moves_to_folded_part_as_long_quiet():
    now = 10 * 86400
    rows = [dict(id='fresh', state='open', severity='critical', title='Сеть', updated_at=now - 3600),
            dict(id='old', state='open', severity='critical', title='Диск', updated_at=now - 3 * 86400)]
    view = project_open_incidents(rows, now=now)
    assert [r['id'] for r in view['broken']] == ['fresh']
    assert [r['id'] for r in view['folded']] == ['old']
    assert view['folded'][0]['quiet_note'] == 'давно не повторялось'
    assert view['folded_count'] == 1
    wide = project_open_incidents(rows, now=now, broken_window=4 * 86400)
    assert {r['id'] for r in wide['broken']} == {'fresh', 'old'}


def test_console_overview_reads_bounded_pages(tmp_path):
    from notification_center.core import NotificationCenter
    from notification_center.open_incidents import console_overview
    center = NotificationCenter(tmp_path / 'db', {'p': dict(project='demo', max_severity='emergency')},
                                default_quiet_hours=[])
    with center._connection:
        center._connection.executemany(
            "INSERT INTO incidents(id,project,recipient,kind,severity,title,body,dedup_key,state,occurrences,"
            "created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
            ((f'i{n:05d}', 'demo', 'me', 'incident', 'critical' if n % 2 else 'notice', 'Проблема ' + ''.join(chr(97 + n // 26 ** d % 26) for d in range(3)), '',
              f'k{n}', 'open', 1, 1, 200000 - 50 * n) for n in range(3000)))
        center._connection.execute(
            "INSERT INTO runtime_settings(key,value,updated_at) VALUES('broken_signal_hours','1',0)")
    statements = []
    center._read_connection.set_trace_callback(statements.append)
    overview = console_overview(center, now=200000)['open_incident_overview']
    center._read_connection.set_trace_callback(None)
    assert all(' LIMIT ' in s.upper() or 'COUNT(' in s.upper() for s in statements if 'FROM INCIDENTS' in s.upper())
    assert len(overview['broken']) <= 100 and len(overview['folded']) <= 100
    assert overview['broken'] and all(r['severity'] == 'critical' for r in overview['broken'])
    assert overview['folded_count'] == 3000 - len(overview['broken'])


def test_dashboard_folds_long_quiet_critical_with_plain_note():
    from notification_center.admin_http import _incident_overview
    overview = project_open_incidents([
        dict(id='a', state='open', severity='critical', title='Сеть упала', updated_at=99_000),
        dict(id='b', state='open', severity='critical', title='Диск полон', updated_at=1)], now=100_000)
    page = _incident_overview({'open_incident_overview': overview})
    broken = page.split('<h2>Сейчас сломано</h2>', 1)[1].split('</ul>', 1)[0]
    folded = page.split('<details><summary>', 1)[1].split('</details>', 1)[0]
    assert 'Сеть упала' in broken and 'Диск полон' not in broken
    assert 'Диск полон' in folded and 'давно не повторялось' in folded


def test_critical_one_time_name_uses_critical_age_not_notice_age():
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
      CREATE TABLE incidents(id TEXT,kind TEXT,severity TEXT,state TEXT,created_at REAL,updated_at REAL,project TEXT,resolved_at REAL,event_type TEXT,last_signal_at REAL);
      CREATE TABLE incident_lifecycle(incident_id TEXT,attempt_state TEXT,session_id TEXT);
      CREATE TABLE runtime_settings(key TEXT PRIMARY KEY,value TEXT,updated_at REAL);
      CREATE TABLE deliveries(id TEXT,incident_id TEXT,channel TEXT,status TEXT,created_at REAL,updated_at REAL,last_error TEXT);
      INSERT INTO incidents VALUES ('c','incident','critical','open',1,1,'demo',NULL,'user.ban',NULL);
      INSERT INTO incidents VALUES ('u','incident','notice','open',1,1,'demo',NULL,'urban.traffic',NULL);
      INSERT INTO incidents VALUES ('n','incident','notice','open',1,1,'demo',NULL,'user.ban',NULL);
    """)
    assert close_silent_incidents(db, now=1 + 2 * 86400) == 2
    assert [r[0] for r in db.execute("SELECT id FROM incidents WHERE state='closed_silent' ORDER BY id")] == ['n', 'u']
