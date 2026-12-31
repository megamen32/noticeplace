#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-only
"""Drill of the repair runner without Agent Herder, on a separate Notice Place.

    python3 scripts/repair-direct-drill.py            # a stand-in opencode: fast, no model
    python3 scripts/repair-direct-drill.py --real     # the real OpenCode and its models
    python3 scripts/repair-direct-drill.py --real --cheap   # real OpenCode, GLM only

A stand-in herder (a process that answers /health) dies. The runner, which cannot reach
herder, claims the critical job, starts one session, the session brings the stand-in back,
and the source's own check closes the incident. Then herder is up again: neither herder nor
the runner starts anything a second time. Nothing here touches a real service or a person.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'tests'))

from notification_center import herder_bans_store  # noqa: E402
from notification_center.core import NotificationCenter  # noqa: E402
from notification_center.http_api import build_handler  # noqa: E402
from notification_center.repair_pull_store import issue_worker_token  # noqa: E402
from fake_opencode import install  # noqa: E402

PROJECT, DIAGNOSIS = 'drill', 'gptadmin.agent:health-diagnosis'
PLACES = {'gpt/maha': ['opencode-noticeplace-local/opencodex/main'], 'gpt/pro100': ['opencode-noticeplace-local/opencodex'],
          'glm/glm-pro': ['opencode-noticeplace-local/zai-coding-plan-herder-glm-pro'],
          'glm/glm-max': ['opencode-noticeplace-local/zai-coding-plan-herder-glm-max']}


def say(message: str) -> None:
    print(time.strftime('%H:%M:%S'), 'drill:', message, flush=True)


# ---- the stand-in for herder: a process that answers /health ------------------------------

def stand_in(port: int, folder: str) -> int:
    folder = Path(folder)
    (folder / 'herder.pid').write_text(str(os.getpid()))
    (folder / 'herder.port').write_text(str(port))

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == '/health' else 404)
            self.end_headers()
            self.wfile.write(b'{"ok": true}')

        def log_message(self, *args):
            pass
    ThreadingHTTPServer(('127.0.0.1', port), Health).serve_forever()
    return 0


def health(port: int) -> bool:
    try:
        with urllib.request.urlopen(f'http://127.0.0.1:{port}/health', timeout=2) as response:
            return response.status == 200 and json.loads(response.read()).get('ok') is True
    except (urllib.error.URLError, OSError, ValueError):
        return False


def start_stand_in(port: int, folder: str) -> int:
    """What the repair session runs: bring the stand-in back on its port, and wait until it answers."""
    if health(port):
        print('up')
        return 0
    subprocess.Popen([sys.executable, __file__, '--stand-in', '--port', str(port), '--dir', folder],
                     start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    for _ in range(100):
        if health(port):
            print('up')
            return 0
        time.sleep(0.1)
    print('the stand-in did not come up', file=sys.stderr)
    return 1


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


# ---- the drill itself ----------------------------------------------------------------------

def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('--real', action='store_true', help='the real OpenCode instead of the stand-in')
    parser.add_argument('--cheap', action='store_true', help='with --real: GLM only (OpenCodex counts as down)')
    parser.add_argument('--keep', action='store_true', help='keep the drill folder')
    parser.add_argument('--stand-in', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--start-stand-in', action='store_true', help=argparse.SUPPRESS)
    parser.add_argument('--port', type=int, help=argparse.SUPPRESS)
    parser.add_argument('--dir', help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.stand_in:
        return stand_in(args.port, args.dir)
    if args.start_stand_in:
        return start_stand_in(args.port, args.dir)

    root = Path('/tmp/opencode') / f'np-direct-drill-{int(time.time())}'
    root.mkdir(parents=True)
    port = free_port()
    restart = f'python3 {ROOT / "scripts" / "repair-direct-drill.py"} --start-stand-in --port {port} --dir {root}'
    assert start_stand_in(port, str(root)) == 0
    say(f'stand-in herder is up on 127.0.0.1:{port}; the drill folder is {root}')

    center = NotificationCenter(root / 'drill.db', {
        'source': {'project': PROJECT, 'max_severity': 'emergency', 'principal_id': 'drill-watchdog',
                   'verification_sources': ['probe']}})
    herder_bans_store.save(center, herder_bans_store.rule.normalize({
        'accounts': {'maha': ['opencodex'], 'pro100': ['opencodex'], 'glm-pro': ['zai-coding-plan'], 'glm-max': ['zai-coding-plan']},
        'accountProviders': {name: {'zai-coding-plan': 'zai-coding-plan-herder-' + name} for name in ('glm-pro', 'glm-max')},
        'accountPlaces': PLACES, 'off': [], 'places': {}, 'projects': {PROJECT: {}}}), 'agent-herder')
    server = ThreadingHTTPServer(('127.0.0.1', 0), build_handler(center, 'health', 'mcp'))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f'http://127.0.0.1:{server.server_port}'

    def call(path, body, bearer, method='POST'):
        request = urllib.request.Request(base + path, json.dumps(body).encode() if body is not None else None, method=method,
                                         headers={'Authorization': 'Bearer ' + bearer, 'Content-Type': 'application/json',
                                                  'Idempotency-Key': 'drill:' + path + ':' + str(time.time())})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b'{}')

    (root / 'work').mkdir()  # the session runs in an empty folder: nothing of the repo or of home is its business
    (root / 'token').write_text(issue_worker_token(center, 'np-direct', [PROJECT]) + '\n')
    (root / 'token').chmod(0o600)
    herder_token = issue_worker_token(center, 'agent-herder', [PROJECT])
    config = {
        'noticeplace_url': base, 'token_file': str(root / 'token'), 'session_base_url': 'https://opencode.bezrabotnyi.com',
        'herder_url': f'http://127.0.0.1:{port}/health', 'instance': 'opencode-noticeplace-local',
        'ocx_health': 'http://127.0.0.1:9/healthz' if args.cheap else None,
        'workdir': str(root / 'work'), 'waited_seconds': 60, 'poll_seconds': 10, 'max_seconds': 1500,
        'notes': f'This is a drill on a separate Notice Place (database {root / "drill.db"}); nobody and no real service is involved.',
    }
    (root / 'config.json').write_text(json.dumps(config))
    (root / 'config.json').chmod(0o600)

    # 1. herder dies: no process answers on the port.
    os.kill(int((root / 'herder.pid').read_text()), signal.SIGKILL)
    for _ in range(50):
        if not health(port):
            break
        time.sleep(0.1)
    (root / 'herder.pid').unlink()
    assert not health(port)

    # 2. the watchdog reports it as a critical incident; the job is due at once (backdated past the two-minute settle).
    event = dict(schema='notify.event.v1', kind='incident', severity='critical', project=PROJECT, recipient='health',
                 title='Agent Herder (stand-in) is down', dedup_key='herder-down', event_type='health.degraded',
                 source_id='probe', host_id='drill-host', signal_type='http', correlation_id='episode:herder',
                 observed_at=int(time.time()), body=(
                     f'GET http://127.0.0.1:{port}/health fails: no process listens on the port. Nothing else is broken.\n'
                     f'Check: curl -s -m 3 http://127.0.0.1:{port}/health  (expected: {{"ok": true}})\n'
                     f'Repair: run exactly this command and wait until it prints "up":\n  {restart}\n'
                     'Way back: not needed, the stand-in is a drill process. Do not touch agent-herder.service or any other service.'))
    inc = center.create_event('source', 'drill:intake', event)['incident_id']
    with center._connection:
        center._schedule_delivery(inc, DIAGNOSIS, 'incident', time.time(), center._health_agent_delivery_target())
        center._connection.execute('UPDATE deliveries SET created_at=created_at-130, due_at=due_at-130 WHERE incident_id=?', (inc,))
    say(f'incident {inc} is open: {center.get_incident(inc)["state"]}')

    # 3. the source checks for itself when the report asks: healthy only once the stand-in really answers.
    checked = []

    def source_loop():
        while not done.wait(2):
            status, page = call(f'/v1/verification-requests?project={PROJECT}&source_id=probe', None, 'source', 'GET')
            for request in (page or {}).get('requests', []) if status == 200 else []:
                state = 'healthy' if health(port) else 'degraded'
                _, answer = call(f'/v1/incidents/{inc}/health/check-result', {
                    'request_id': request['request_id'], 'generation': request['generation'],
                    'observed_state': state, 'evidence_refs': [f'GET /health on 127.0.0.1:{port}: {state}']}, 'source')
                checked.append((state, answer.get('observed_state')))

    done = threading.Event()
    threading.Thread(target=source_loop, daemon=True).start()

    # 4. the runner: herder is unreachable for it. One round at a time, as its unit would run.
    env = dict(os.environ, PYTHONPATH=str(ROOT))
    if not args.real:
        install(root / 'bin')
        env.update(PATH=f"{root / 'bin'}:{os.environ['PATH']}", FAKE_OPENCODE_LOG=str(root / 'opencode.log'),
                   FAKE_OPENCODE_RUN=restart)
    runner = [sys.executable, '-m', 'notification_center.repair_direct', '--project', PROJECT, '--config', str(root / 'config.json'),
              '--state-dir', str(root / 'state'), '--once']
    starts = []
    for attempt in range(3):
        run = subprocess.run(runner, cwd=ROOT, env=env, capture_output=True, text=True, timeout=1700)
        print(run.stdout.rstrip(), run.stderr.rstrip(), sep='\n' if run.stderr else '')
        starts += [line for line in run.stdout.splitlines() if ' repair-direct: start ' in line]
        for _ in range(90):  # the report asks the source for its own check: give it time to answer
            if center.get_incident(inc)['state'] == 'resolved':
                break
            time.sleep(0.5)
        if center.get_incident(inc)['state'] == 'resolved':
            break
        say(f'round {attempt + 1}: incident is {center.get_incident(inc)["state"]}, source checks so far {checked}')
    done.set()

    # 5. the proofs.
    incident = center.get_incident(inc)
    lease = center._connection.execute('SELECT worker, request_key, report_json, session_json FROM repair_pull_leases').fetchone()
    report = json.loads(lease['report_json']) if lease and lease['report_json'] else None
    session = json.loads(lease['session_json']) if lease and lease['session_json'] else None
    ok = True

    def proof(name: str, holds: bool, detail: str) -> None:
        nonlocal ok
        ok &= holds
        say(f'{"PASS" if holds else "FAIL"} {name}: {detail}')
    proof('the runner claimed the job as np-direct', bool(lease) and lease['worker'] == 'np-direct' and lease['request_key'].startswith(f'direct:{PROJECT}:'),
          f"worker={lease['worker'] if lease else None} key={lease['request_key'] if lease else None}")
    proof('exactly one session started', len(starts) == 1, f'{len(starts)} start(s): ' + (starts[0].split('repair-direct: ')[-1] if starts else 'none'))
    proof('the session is linked and reported done', bool(session) and bool(report) and report['outcome'] == 'done',
          f"session={session['id'] if session else None} outcome={report['outcome'] if report else None} summary={report['summary'][:120] if report else None}")
    proof('the stand-in herder is back', health(port), f'GET http://127.0.0.1:{port}/health')
    proof('the source check closed the incident', incident['state'] == 'resolved', f'state={incident["state"]} checks={checked}')

    # 6. herder is up again: it starts nothing, and the runner stays out.
    time.sleep(3)
    claim_status, claimed = call('/v1/repair-jobs/claim', {'request_key': 'agent-herder:after'}, herder_token)
    run = subprocess.run(runner, cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
    later = [line for line in run.stdout.splitlines() if ' repair-direct: start ' in line]
    proof('herder back up starts nothing a second time',
          claim_status == 200 and 'job' in claimed and claimed['job'] is None and run.returncode == 0 and not later,
          f'herder claim HTTP {claim_status} job={claimed.get("job")}; runner exit={run.returncode}, starts={len(later)}')
    turns = len((root / 'opencode.log').read_text().splitlines()) if (root / 'opencode.log').exists() else None
    say(f'stand-in opencode turns: {turns}' if turns is not None else 'real OpenCode ran the session')

    server.shutdown()
    server.server_close()
    center._connection.close()
    if health(port):
        os.kill(int((root / 'herder.pid').read_text()), signal.SIGKILL)
    if ok and not args.keep:
        subprocess.run(['rm', '-rf', str(root)], check=False)
    say('DRILL PASSED' if ok else 'DRILL FAILED')
    return 0 if ok else 1


if __name__ == '__main__':
    raise SystemExit(main())
