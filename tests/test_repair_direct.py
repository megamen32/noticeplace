"""The reserve runner (notification_center.repair_direct): it claims when herder does not, starts an
OpenCode session itself, asks the bans copy before every start, reports, and the source check closes."""
import fcntl
import json
import os
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from notification_center import herder_bans_store
from notification_center import repair_direct as runner
from notification_center.core import NotificationCenter
from notification_center.http_api import build_handler
from notification_center.repair_pull_store import authenticate, claim, issue_worker_token
from tests.fake_opencode import install

DIAGNOSIS = 'gptadmin.agent:health-diagnosis'
GPT0, GPT1 = 'minimax-coding-plan/maha/gpt-6.2-sol-high', 'minimax-coding-plan/gpt-6.2-sol-high'
GLM = 'minimax-coding-plan/glm-5.4'
PLACES = {'gpt/maha': ['opencode-noticeplace-local/minimax-coding-plan/main'],
          'gpt/pro100': ['opencode-noticeplace-local/minimax-coding-plan'],
          'glm/glm-pro': ['opencode-noticeplace-local/minimax-coding-plan/glm-5.4']}


def bans_of(center, **rules):
    """Keep the copy of herder's bans as herder would have (the accounts of the runner's models, here)."""
    view = {'accounts': {'maha': ['minimax-coding-plan'], 'pro100': ['minimax-coding-plan'], 'glm-pro': ['minimax-coding-plan']},
            'accountPlaces': PLACES, 'off': [], 'places': {}, 'projects': {'test': rules}}
    herder_bans_store.save(center, herder_bans_store.rule.normalize(view), 'agent-herder')


@pytest.fixture
def stack(tmp_path, monkeypatch):
    """A Notice Place on HTTP with herder's bans copy, a stand-in herder health endpoint and a stand-in opencode."""
    center = NotificationCenter(tmp_path / 'np.db', {
        'source': {'project': 'test', 'max_severity': 'emergency', 'principal_id': 'watchdog',
                   'verification_sources': ['probe']}})
    bans_of(center)
    server = ThreadingHTTPServer(('127.0.0.1', 0), build_handler(center, 'health', 'mcp'))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    herder = {'up': True}

    class Health(BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if herder['up'] else 503)
            self.end_headers()
            self.wfile.write(b'{"ok": true}' if herder['up'] else b'{"ok": false}')

        def log_message(self, *args):
            pass
    hserver = ThreadingHTTPServer(('127.0.0.1', 0), Health)
    threading.Thread(target=hserver.serve_forever, daemon=True).start()
    install(tmp_path / 'bin')
    monkeypatch.setenv('PATH', f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setenv('FAKE_OPENCODE_LOG', str(tmp_path / 'opencode.log'))
    token = issue_worker_token(center, 'np-direct', ['test'])
    (tmp_path / 'token').write_text(token + '\n')
    token_file = tmp_path / 'token'
    token_file.chmod(0o600)
    herder_token = issue_worker_token(center, 'fake-herder', ['test'])

    def call(path, body, bearer):
        import urllib.error
        import urllib.request
        request = urllib.request.Request(f'http://127.0.0.1:{server.server_port}' + path, json.dumps(body).encode(),
                                         method='POST', headers={'Authorization': 'Bearer ' + bearer,
                                                                 'Content-Type': 'application/json'})
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, json.loads(response.read())
        except urllib.error.HTTPError as error:
            return error.code, json.loads(error.read() or b'{}')

    def config(**extra):
        path = tmp_path / 'config.json'
        path.write_text(json.dumps({
            'noticeplace_url': f'http://127.0.0.1:{server.server_port}', 'token_file': str(token_file),
            'session_base_url': 'https://opencode.example', 'workdir': str(tmp_path),
            'herder_url': f'http://127.0.0.1:{hserver.server_port}/health', 'ocx_health': None,
            'gpt': [[GPT0, 'minimax-coding-plan/maha/gpt-6.3-astra'],
                    [GPT1, 'minimax-coding-plan/gpt-6.3-astra']], 'glm': [GLM],
            'waited_seconds': 60, 'poll_seconds': 10, **extra}))
        return path

    def run(path=None):
        return runner.main(['--project', 'test', '--config', str(path or config()), '--state-dir', str(tmp_path / 'state'),
                            '--once'])

    def turns():
        log = tmp_path / 'opencode.log'
        return [json.loads(line) for line in log.read_text().splitlines()] if log.exists() else []

    thing = SimpleNamespace(center=center, herder=herder, token_file=token_file, herder_token=herder_token,
                            call=call, config=config, run=run, turns=turns, tmp=tmp_path)
    try:
        yield thing
    finally:
        server.shutdown()
        server.server_close()
        hserver.shutdown()
        hserver.server_close()
        center._connection.close()


def incident(center, key='probe', severity='critical', back=1000):
    """A job that is due now (a new one waits two minutes) and, with `back`, has waited that long."""
    event = dict(schema='notify.event.v1', kind='incident', severity=severity, project='test', recipient='health',
                 title='Herder is down', body='herder /health does not answer', dedup_key=key, event_type='health.degraded',
                 source_id='probe', host_id='host', signal_type='http', correlation_id='episode:' + key, observed_at=100)
    incident_id = center.create_event('source', 'intake:' + key, event)['incident_id']
    with center._connection:
        center._schedule_delivery(incident_id, DIAGNOSIS, 'incident', time.time(), center._health_agent_delivery_target())
        center._connection.execute('UPDATE deliveries SET created_at=created_at-?, due_at=due_at-? WHERE incident_id=?',
                                   (back, back, incident_id))
    return incident_id


def source_check(center, incident_id, state='healthy'):
    life = center.get_incident(incident_id)['lifecycle']
    return center.record_source_check('source', incident_id, 'check-' + state + str(time.time()), dict(
        request_id=life['request_id'], generation=life['generation'], observed_state=state, evidence_refs=['probe ' + state]))


def worker(stack, name='np-direct'):
    return authenticate(stack.center, Path(stack.token_file).read_text().strip()) if name == 'np-direct' else \
        authenticate(stack.center, stack.herder_token)


# ---- the server: claim-overdue hands out only a critical job that waited ------------------

def test_claim_overdue_hands_out_only_a_critical_job_that_waited(stack):
    center = stack.center
    quiet = incident(center, 'quiet', severity='notice')
    late = incident(center, 'late')
    herder = worker(stack, 'fake-herder')
    body = {'request_key': 'h1', 'waited_seconds': 100}
    job = claim(center, herder, body, waited=100)
    assert job['incident']['id'] == late and job['incident']['severity'] == 'critical'
    assert claim(center, herder, {'request_key': 'h2'}, waited=100) is None  # the quiet one is hers alone
    assert claim(center, herder, {'request_key': 'h3'})['incident']['id'] == quiet


def test_claim_overdue_over_http_validates_and_leaves_fresh_jobs_to_herder(stack):
    center = stack.center
    inc = incident(center, 'fresh', back=200)
    status, answer = stack.call('/v1/repair-jobs/claim-overdue', {'request_key': 'r1', 'waited_seconds': 300}, stack.herder_token)
    assert status == 200 and answer['job'] is None  # critical, but it waited less than the runner was told
    status, answer = stack.call('/v1/repair-jobs/claim-overdue', {'request_key': 'r2', 'waited_seconds': 5}, stack.herder_token)
    assert status == 400 and 'waited_seconds' in answer['error']
    assert stack.call('/v1/repair-jobs/claim-late', {'request_key': 'r3'}, stack.herder_token)[0] == 404
    status, answer = stack.call('/v1/repair-jobs/claim-overdue', {'request_key': 'r4', 'waited_seconds': 200}, stack.herder_token)
    assert status == 200 and answer['job']['incident']['id'] == inc
    assert answer['job']['request_key'] == 'r4'
    assert stack.call('/v1/repair-jobs/claim-overdue', {'request_key': 'r5', 'waited_seconds': 60}, stack.herder_token)[1]['job'] is None


# ---- the runner end to end -----------------------------------------------------------------

def test_herder_down_the_runner_repairs_and_herder_back_starts_nothing(stack):
    center = stack.center
    inc = incident(center)
    stack.herder['up'] = False
    assert stack.run() == 0
    turns = stack.turns()
    assert len(turns) == 1 and turns[0]['model'] == GPT0
    job_id = center._connection.execute("SELECT id FROM deliveries WHERE incident_id=? AND channel=?", (inc, DIAGNOSIS)).fetchone()[0]
    assert turns[0]['session'] == 'ses_npdirect_' + job_id
    assert 'way back first' in turns[0]['prompt'] and 'Herder is down' in turns[0]['prompt']
    life = center.get_incident(inc)['lifecycle']
    assert life['verification_state'] == 'due'  # the report asked the source for its own check
    assert center.latest_health_agent_session(inc)['session_id'] == turns[0]['session']
    assert source_check(center, inc)['observed_state'] == 'healthy'
    assert center.get_incident(inc)['state'] == 'resolved'
    claimed = center._connection.execute('SELECT worker, request_key FROM repair_pull_claims').fetchall()
    assert [tuple(row) for row in claimed] == [('np-direct', 'direct:test:' + json.loads((stack.tmp / 'state' / 'test.json').read_text())['seed'] + ':0')]
    assert json.loads((stack.tmp / 'state' / 'test.json').read_text())['phase'] == 'idle'

    stack.herder['up'] = True  # herder is back: nothing is started a second time
    assert stack.run() == 0
    assert stack.call('/v1/repair-jobs/claim', {'request_key': 'h9'}, stack.herder_token)[1]['job'] is None
    assert len(stack.turns()) == 1


def test_herder_up_the_runner_takes_only_a_critical_job_nobody_claimed_in_time(stack):
    center = stack.center
    late = incident(center)
    quiet = incident(center, 'quiet', severity='notice')
    assert stack.run() == 0
    turns = stack.turns()
    assert [t['model'] for t in turns] == [GPT0]
    assert 'Herder is down' in turns[0]['prompt']
    assert center.get_incident(quiet)['state'] == 'open'
    assert center._connection.execute("SELECT status FROM deliveries WHERE incident_id=? AND channel=?", (quiet, DIAGNOSIS)).fetchone()[0] == 'queued'
    assert source_check(center, late)['observed_state'] == 'healthy'


def test_an_older_server_without_claim_overdue_keeps_the_runner_out_until_herder_is_down(stack, monkeypatch):
    center = stack.center
    incident(center)
    real = runner.Api.post
    monkeypatch.setattr(runner.Api, 'post', lambda self, path, body: (404, {'error': 'not found'})
                        if path.endswith('claim-overdue') else real(self, path, body))
    assert stack.run() == 0  # herder is up and the server has no claim-overdue: nothing is claimed, nothing starts
    assert stack.turns() == []
    assert json.loads((stack.tmp / 'state' / 'test.json').read_text())['overdue_retry_at'] > time.time()
    stack.herder['up'] = False
    assert stack.run() == 0  # herder down: the plain claim works on any server
    assert [t['model'] for t in stack.turns()] == [GPT0]


def test_no_herder_at_all_claims_at_once_and_keeps_a_bans_copy(stack):
    center = stack.center
    center._connection.execute('DELETE FROM herder_bans_copy')  # nobody ever sent a list
    center._connection.commit()
    incident(center, severity='notice')
    assert stack.run(stack.config(herder_url=None, bans={'projects': {'test': {}}})) == 0
    assert [t['model'] for t in stack.turns()] == [GPT0]
    copy = herder_bans_store.load(center)
    assert copy['source'] == 'np-direct' and copy['view']['projects']['test'] == {'without': [], 'onlyAccounts': [], 'exceptAccounts': [], 'parts': []}


def test_no_copy_of_the_bans_starts_nothing_and_says_so(stack):
    center = stack.center
    inc = incident(center)
    center._connection.execute('DELETE FROM herder_bans_copy')
    center._connection.commit()
    stack.herder['up'] = False
    assert stack.run() == 0
    assert stack.turns() == []
    report = json.loads(center._connection.execute('SELECT report_json FROM repair_pull_leases').fetchone()[0])
    assert report['outcome'] == 'not_done' and 'no_copy' in report['summary']
    assert center.latest_health_agent_session(inc) is None


def test_a_refused_or_unknown_start_starts_nothing_and_the_report_says_why(stack):
    center = stack.center
    inc = incident(center)
    bans_of(center, exceptAccounts=['gpt/maha', 'gpt/pro100', 'glm/glm-pro'])
    stack.herder['up'] = False
    assert stack.run() == 0
    assert stack.turns() == []  # nothing started on a refused account
    lease = center._connection.execute('SELECT report_json FROM repair_pull_leases').fetchone()[0]
    report = json.loads(lease)
    assert report['outcome'] == 'not_done' and 'account_not_allowed' in report['summary']
    assert center.latest_health_agent_session(inc) is None


def test_the_account_with_more_room_goes_first_and_the_copy_decides_the_account(stack):
    center = stack.center
    incident(center)
    bans_of(center, exceptAccounts=['gpt/maha'])
    stack.herder['up'] = False
    assert stack.run() == 0
    assert [t['model'] for t in stack.turns()] == [GPT1]  # maha is refused: Sol high on the other account


def test_gpt_out_of_room_or_refusing_hands_the_job_to_glm(stack, monkeypatch):
    center = stack.center
    incident(center, 'one')
    monkeypatch.setenv('FAKE_OPENCODE_FAIL', '/gpt-')
    monkeypatch.setenv('FAKE_OPENCODE_ERROR', 'You hit the usage limit')
    stack.herder['up'] = False
    assert stack.run() == 0
    turns = stack.turns()
    assert [t['model'] for t in turns] == [GPT0, GPT1, GLM]  # maha out of room: the other account, then GLM
    assert len({t['session'] for t in turns}) == 1
    assert set(json.loads((stack.tmp / 'state' / 'test.json').read_text())['limited']) == {'gpt0', 'gpt1'}
    incident(center, 'two')
    monkeypatch.setenv('FAKE_OPENCODE_FAIL', 'maha/')  # maha is still out of room
    saved = json.loads((stack.tmp / 'state' / 'test.json').read_text())
    saved['limited'] = {'gpt0': time.time()}  # only maha rested: pro100 has more room and goes first
    (stack.tmp / 'state' / 'test.json').write_text(json.dumps(saved))
    assert stack.run() == 0  # the next job starts on the account that rested
    assert [t['model'] for t in stack.turns()][3:] == [GPT1]


def test_opencodex_down_goes_to_glm_from_the_start(stack):
    center = stack.center
    incident(center)
    stack.herder['up'] = False
    server = stack.config(ocx_health='http://127.0.0.1:9/healthz')  # nothing listens there
    assert stack.run(server) == 0
    assert [t['model'] for t in stack.turns()] == [GLM]


def test_session_is_fenced_before_launch_even_if_herder_returns_after_lease_expiry(stack, monkeypatch):
    center = stack.center
    inc = incident(center)
    stack.herder['up'] = False
    run = runner.run_opencode

    def before_launch(config, session, model, prompt, kill):
        lease = center._connection.execute('SELECT session_json, lease_until FROM repair_pull_leases').fetchone()
        assert json.loads(lease['session_json'])['id'] == session
        assert claim(center, worker(stack, 'herder'), {'request_key': 'herder:back'}, now=lease['lease_until'] + 1) is None
        return run(config, session, model, prompt, kill)

    monkeypatch.setattr(runner, 'run_opencode', before_launch)
    assert stack.run() == 0
    assert len(stack.turns()) == 1
    assert source_check(center, inc)['observed_state'] == 'healthy'
    assert center.get_incident(inc)['state'] == 'resolved'


def test_lost_first_claim_response_reuses_key_on_restart(stack, monkeypatch):
    inc = incident(stack.center)
    stack.herder['up'] = False
    post = runner.Api.post
    admitted = []

    def lost_claim(self, path, body):
        result = post(self, path, body)
        if path.endswith('/claim'):
            assert result[0] == 200 and result[1]['job']['job_id']
            admitted.append(body['request_key'])
            if len(admitted) == 1:
                return 0, None
        return result

    monkeypatch.setattr(runner.Api, 'post', lost_claim)
    assert stack.run() == 0 and not stack.turns()
    assert stack.run() == 0 and len(stack.turns()) == 1
    assert len(admitted) == 2 and admitted[0] == admitted[1]
    assert source_check(stack.center, inc)['observed_state'] == 'healthy'


def test_allowed_verdict_without_durable_admission_does_not_launch(stack, monkeypatch):
    incident(stack.center)
    stack.herder['up'] = False
    post = runner.Api.post

    def old_heartbeat(self, path, body):
        status, response = post(self, path, body)
        if path.endswith('/heartbeat'):
            response.pop('session_admitted', None)
        return status, response

    monkeypatch.setattr(runner.Api, 'post', old_heartbeat)
    assert stack.run() == 1
    assert not stack.turns()


def test_a_restart_resumes_the_same_session_with_a_continue_prompt(stack):
    center = stack.center
    inc = incident(center)
    job = claim(center, worker(stack), {'request_key': 'direct:test:seed:1', 'lease_seconds': 600})
    (stack.tmp / 'state').mkdir()
    (stack.tmp / 'state' / 'test.json').write_text(json.dumps({
        'phase': 'working', 'seed': 'seed', 'n': 1, 'key': 'direct:test:seed:1', 'job': job,
        'session_id': runner.session_id(job), 'replies': 0, 'started': True}))
    assert stack.run() == 0
    turns = stack.turns()
    assert len(turns) == 1 and turns[0]['prompt'].startswith(runner.CONTINUE_PROMPT)
    assert turns[0]['session'] == runner.session_id(job)
    assert center.get_incident(inc)['lifecycle']['verification_state'] == 'due'


@pytest.mark.parametrize('failure', [302, 503])
def test_a_report_notice_place_does_not_take_is_sent_again(stack, monkeypatch, failure):
    center = stack.center
    incident(center)
    stack.herder['up'] = False
    real = runner.Api.post
    monkeypatch.setattr(runner.Api, 'post', lambda self, path, body: (failure, None)
                        if path.endswith('/report') else real(self, path, body))
    assert stack.run() == 1  # the answer stays stored as `reporting`
    saved = json.loads((stack.tmp / 'state' / 'test.json').read_text())
    assert saved['phase'] == 'reporting' and saved['answer']['outcome'] == 'done'
    monkeypatch.setattr(runner.Api, 'post', real)
    assert stack.run() == 0  # the next round sends it, and no session runs a second time
    assert len(stack.turns()) == 1
    assert center._connection.execute('SELECT report_json FROM repair_pull_leases').fetchone()[0]


# ---- the pieces on their own ----------------------------------------------------------------

def test_the_last_json_object_with_an_outcome_is_the_answer():
    said = 'I looked at it.\n{"outcome": "done", "summary": "a } brace", "options": []}\nThanks.'
    assert runner.answer_from_text(said)['summary'] == 'a } brace'
    plain = runner.answer_from_text('Could not reach the host.')
    assert plain == {'outcome': 'not_done', 'summary': 'Could not reach the host.', 'options': []}
    assert runner.answer_from_text('')['summary'] == 'no answer'


def test_the_report_is_what_notice_place_accepts():
    job = {'kind': 'diagnosis', 'plan': None}
    answer = {'outcome': 'needs_owner', 'summary': 'x' * 1000, 'options': [
        {'id': 'Restart Now!', 'title': 'Перезапустить'}, {'id': '!!', 'title': 'x'}, {'title': 'no id'},
        {'id': 'Restart Now', 'title': 'Duplicate after normalization'}]}
    body = runner.report_body('k', answer, job, {'harness': 'opencode', 'id': 'ses_1', 'base_url': 'https://x'})
    assert body['outcome'] == 'needs_owner' and len(body['summary']) <= 900
    assert [o['id'] for o in body['options']] == ['restart-now', 'option0', 'option1']
    assert body['session'] == {'harness': 'opencode', 'id': 'ses_1', 'base_url': 'https://x'}
    body = runner.report_body('k', {'outcome': 'off_watch', 'summary': 's', 'covers_all': True}, job)
    assert body['outcome'] == 'needs_owner' and body['options'] == [runner._STOP_WATCH] and 'covers_all' not in body
    repair = {'kind': 'repair', 'plan': {'id': 'retire', 'title': 't', 'off_watch': True}}
    assert runner.report_body('k', {'outcome': 'off_watch', 'summary': 's', 'covers_all': True}, repair)['covers_all'] is True


def test_what_a_failed_opencode_run_says_and_where_the_job_goes_next():
    lines = ['{"type":"text","part":{"text":"part"}}', 'not json', '{"type":"error","error":{"type":"provider.no-route","message":"Model unavailable"}}']
    assert runner.run_result(lines, 1) == ('part', 'provider.no-route: Model unavailable')
    assert runner.run_result(['{"type":"text","part":{"text":"ok"}}'], 0) == ('ok', None)
    assert runner.run_result([], 1) == ('', 'opencode exited with 1')
    assert runner.run_result([], 0) == ('', 'no answer')
    order = [('gpt', 'gpt0', GPT0), ('gpt', 'gpt0', 'minimax-coding-plan/maha/gpt-6.3-astra'), ('gpt', 'gpt1', GPT1), ('glm', 'glm', GLM)]
    limited = {}
    assert runner.after_failure(0, order, 'usage limit reached', 1, limited) == 2 and limited == {'gpt0': 1}
    assert runner.after_failure(2, order, 'rate limit', 1, limited) == 3 and limited['gpt1'] == 1
    assert runner.after_failure(0, order, 'provider.no-route: Model unavailable', 1, limited) == 3
    assert runner.after_failure(3, order, 'boom', 1, limited) is None


def test_the_account_that_rested_longer_goes_first():
    config = {'gpt': [[GPT0, 'astra0'], [GPT1, 'astra1']], 'glm': [GLM]}
    assert [c[2] for c in runner.candidates(config, {}, True, 100)] == [GPT0, 'astra0', GPT1, 'astra1', GLM]
    assert [c[2] for c in runner.candidates(config, {'used': {'gpt0': 90, 'gpt1': 10}}, True, 100)] == [GPT1, 'astra1', GPT0, 'astra0', GLM]
    assert [c[2] for c in runner.candidates(config, {'limited': {'gpt0': 50}}, True, 100)] == [GPT1, 'astra1', GLM]
    assert [c[2] for c in runner.candidates(config, {'limited': {'gpt0': 50, 'gpt1': 40}}, True, 100)] == [GLM]
    assert [c[2] for c in runner.candidates(config, {'limited': {'gpt0': 50}}, True, 1850)][0] == GPT0
    assert [c[2] for c in runner.candidates(config, {}, False, 100)] == [GLM]


def test_a_session_id_is_a_continuation_s_own_or_bound_to_the_job():
    assert runner.session_id({'job_id': 'dlv/1:x', 'kind': 'diagnosis'}) == 'ses_npdirect_dlv_1_x'
    assert runner.session_id({'job_id': 'j', 'kind': 'continuation', 'continuation': {'session_id': 'ses_old'}}) == 'ses_old'
    assert runner.session_id({'job_id': 'j', 'kind': 'continuation', 'continuation': {'session_id': 'herder:run:1'}}) == 'ses_npdirect_j'


def test_a_refused_heartbeat_ends_the_turn():
    lost = threading.Event()
    api = SimpleNamespace(heartbeat=lambda *args: (409, {'error': 'this request does not hold the lease'}))
    runner.keep_alive(api, 'job', 'key', {'heartbeat_seconds': 0.01, 'lease_seconds': 600}, threading.Event(), lost, {})
    assert lost.is_set()


def test_the_config_refuses_what_cannot_work(tmp_path):
    (tmp_path / 'token').write_text('npw_x')
    good = {'noticeplace_url': 'https://msg.example', 'token_file': str(tmp_path / 'token'),
            'session_base_url': 'https://opencode.example', 'workdir': str(tmp_path),
            'model': 'minimax-coding-plan/MiniMax-M3.1-Flash'}
    path = tmp_path / 'config.json'

    def load(**extra):
        path.write_text(json.dumps({**good, **extra}))
        return runner.load_config(path, 'test')
    assert load()['project'] == 'test' and load()['model'] == good['model']
    assert load(projects={'test': {'notes': 'herder is agent-herder.service'}})['notes'] == 'herder is agent-herder.service'
    for bad in ({'noticeplace_url': 'http://msg.example'}, {'token_file': 'relative/token'}, {'session_base_url': 'http://x'},
                {'waited_seconds': 5}, {'waited_seconds': 7200}, {'poll_seconds': 300},
                {'model': 'opencodex/model'}, {'model': 'auto/minimax'}, {'model': None}, {'glm': 'x'}, {'instance': 'bad instance'},
                {'workdir': str(tmp_path / 'nope')}, {'herder_url': 'ftp://x'}):
        with pytest.raises(runner.ConfigError):
            load(**bad)
    assert load(herder_url=None)['herder_url'] is None


def test_a_missing_token_stops_the_runner_before_any_call(stack):
    incident(stack.center)
    Path(stack.token_file).unlink()
    assert stack.run() == 2
    assert stack.turns() == []

def test_overdue_404_is_rechecked_after_upgrade(stack, monkeypatch):
    incident(stack.center)
    real = runner.Api.post
    monkeypatch.setattr(runner, 'OVERDUE_RECHECK_SECONDS', 0)
    monkeypatch.setattr(runner.Api, 'post', lambda self, path, body: (404, {})
                        if path.endswith('claim-overdue') else real(self, path, body))
    assert stack.run() == 0 and stack.turns() == []
    monkeypatch.setattr(runner.Api, 'post', real)
    assert stack.run() == 0 and len(stack.turns()) == 1


@pytest.mark.parametrize('route', ['claim', 'claim-overdue'])
def test_project_is_filtered_inside_the_token_scope(stack, route):
    center = stack.center
    other = incident(center, 'other', back=1100)
    with center._connection:
        center._connection.execute("UPDATE incidents SET project='other' WHERE id=?", (other,))
    expected = incident(center, 'own')
    token = issue_worker_token(center, 'multi', ['test', 'other'])
    path = '/v1/repair-jobs/' + route
    body = {'request_key': 'scoped', 'project': 'test', 'waited_seconds': 60}
    status, payload = stack.call(path, {**body, 'project': 'unauthorised'}, token)
    assert status == 403
    status, payload = stack.call(path, body, token)
    assert status == 200 and payload['job']['incident']['id'] == expected
    assert stack.call(path, {**body, 'project': 'other'}, token)[0] == 409
    assert stack.call(path, {**body, 'waited_seconds': 7200}, token)[0] == (400 if route == 'claim-overdue' else 200)
    assert stack.call('/v1/repair-jobs/claim', {'request_key': 'other', 'project': 'other'}, token)[1]['job']['incident']['id'] == other


def test_rejected_report_keeps_answer_and_error_until_corrected(stack, monkeypatch):
    incident(stack.center)
    stack.herder['up'] = False
    real = runner.Api.post
    sent = []

    def reject(self, path, body):
        if path.endswith('/report'):
            sent.append(body)
            return 400, {'error': 'summary is required'}
        return real(self, path, body)

    monkeypatch.setattr(runner.Api, 'post', reject)
    assert stack.run() == 1
    state = runner.State(stack.tmp / 'state' / 'test.json')
    assert state['phase'] == 'reporting' and state['answer']['outcome'] == 'done'
    assert state['report_rejected']['error'] == 'summary is required'
    assert stack.run() == 1 and len(sent) == 1
    state['answer']['summary'] = 'Corrected summary'
    state.save()
    monkeypatch.setattr(runner.Api, 'post', real)
    assert stack.run() == 0 and len(stack.turns()) == 1


def test_redirect_target_never_receives_the_worker_token(stack):
    received = []

    class Target(BaseHTTPRequestHandler):
        def do_GET(self):
            received.append(self.headers.get('Authorization'))
            self.send_response(200)
            self.end_headers()

    class Redirect(BaseHTTPRequestHandler):
        def do_POST(self):
            self.send_response(302)
            self.send_header('Location', f'http://127.0.0.1:{target.server_port}/target')
            self.end_headers()

    target = ThreadingHTTPServer(('127.0.0.1', 0), Target)
    source = ThreadingHTTPServer(('127.0.0.1', 0), Redirect)
    for server in (source, target):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        api = runner.Api({'noticeplace_url': f'http://127.0.0.1:{source.server_port}', 'token_file': str(stack.token_file)})
        assert api.post('/v1/repair-jobs/claim', {}) == (302, None)
        assert not received
    finally:
        for server in (source, target):
            server.shutdown()
            server.server_close()


def test_completed_turn_survives_reply_heartbeat_outage(stack, monkeypatch):
    inc = incident(stack.center)
    real = runner.Api.heartbeat

    def heartbeat(self, *args, **kwargs):
        if stack.turns():
            assert runner.State(stack.tmp / 'state' / 'test.json')['answer']['outcome'] == 'done'
            return 503, {}
        return real(self, *args, **kwargs)

    monkeypatch.setattr(runner.Api, 'heartbeat', heartbeat)
    assert stack.run() == 0 and len(stack.turns()) == 1
    assert stack.center.get_incident(inc)['lifecycle']['verification_state'] == 'due'


def test_restart_recovers_finished_turn_without_another_model_call(stack, monkeypatch):
    inc = incident(stack.center)
    save_answer = runner._save_turn_answer

    def interrupted(*args):
        raise KeyboardInterrupt

    monkeypatch.setattr(runner, '_save_turn_answer', interrupted)
    assert stack.run() == 130 and len(stack.turns()) == 1
    assert (stack.tmp / 'state' / 'test.turn.jsonl').is_file()
    monkeypatch.setattr(runner, '_save_turn_answer', save_answer)
    assert stack.run() == 0 and len(stack.turns()) == 1
    assert stack.center.get_incident(inc)['lifecycle']['verification_state'] == 'due'


def test_reply_window_slides_and_pending_input_survives_restart(stack, monkeypatch):
    incident(stack.center)
    real = runner.Api.heartbeat
    turn = runner._turn
    seen = []

    def heartbeat(self, *args, **kwargs):
        status, body = real(self, *args, **kwargs)
        n = len(stack.turns())
        if status == 200 and n:
            start = 1 if n > 1 else 0
            body['operator_replies'] = [{'id': f'id-{i}', 'text': f'reply {i}', 'at': 42}
                                        for i in range(start, start + 20)]
        return status, body

    def interrupt_before_second_reply(config, state, session, model, prompt, lost, reply=None):
        if reply is not None:
            seen.append(reply['text'])
            if len(seen) == 2:
                raise KeyboardInterrupt
        return turn(config, state, session, model, prompt, lost, reply)

    monkeypatch.setattr(runner.Api, 'heartbeat', heartbeat)
    monkeypatch.setattr(runner, '_turn', interrupt_before_second_reply)
    assert stack.run() == 130 and len(stack.turns()) == 2
    state = runner.State(stack.tmp / 'state' / 'test.json')
    assert state['replies'] == [f'id-{i}' for i in range(20)]
    assert state['pending_reply']['text'] == ['reply 20']
    # The input persisted with the work, even if it is absent from the next HTTP window.
    monkeypatch.setattr(runner.Api, 'heartbeat', real)
    assert stack.run() == 0 and len(stack.turns()) == 3
    assert 'reply 20' in stack.turns()[-1]['prompt']
    assert seen == [[f'reply {i}' for i in range(20)], ['reply 20'], ['reply 20']]


def test_another_runner_cannot_touch_state_or_claim(stack):
    incident(stack.center)
    folder = stack.tmp / 'state'
    folder.mkdir()
    with (folder / 'test.lock').open('w') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert stack.run() == 75
        assert stack.turns() == [] and not (folder / 'test.json').exists()
    assert stack.run() == 0 and len(stack.turns()) == 1

@pytest.mark.parametrize('failed', [False, True])
def test_sigterm_reconciles_exact_turn_without_restart(stack, monkeypatch, failed):
    inc = incident(stack.center)
    monkeypatch.setenv('FAKE_OPENCODE_SLEEP', '30')
    config = stack.config()
    folder = stack.tmp / 'state'
    argv = [sys.executable, '-m', 'notification_center.repair_direct', '--project', 'test',
            '--config', str(config), '--state-dir', str(folder), '--once']
    with subprocess.Popen(argv) as proc:
        try:
            until = time.monotonic() + 10
            while not stack.turns() and proc.poll() is None and time.monotonic() < until:
                time.sleep(0.05)
            assert len(stack.turns()) == 1
            proc.terminate()
            assert proc.wait(timeout=5) == 130
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait()
    # If the detached child were still alive it would hold the inherited project lock.
    assert stack.run(config) == 1 and len(stack.turns()) == 1
    state = runner.State(folder / 'test.json')
    assert state['running']['status'] == 'reconciliation_pending'
    assert state.transcript.exists()
    assert stack.center._connection.execute('SELECT report_json FROM repair_pull_leases').fetchone()[0] is None
    status, claimed = stack.call('/v1/repair-jobs/claim', {'request_key': 'herder-back'}, stack.herder_token)
    assert status == 200 and claimed['job'] is None

    receipt = stack.tmp / 'opencode-export.json'
    monkeypatch.setenv('FAKE_OPENCODE_EXPORT', str(receipt))
    answered = {'role': 'assistant', 'finish': 'stop', 'time': {'completed': 2}}
    answer = [{'type': 'text', 'text': '{"outcome":"done","summary":"Починил."}'}]
    export = {'info': {'id': state['session_id']}, 'messages': [
        {'info': {'role': 'user', 'id': 'earlier'}, 'parts': [{'type': 'text', 'text': 'Earlier turn'}]},
        {'info': {**answered, 'parentID': 'earlier'}, 'parts': answer},
        {'info': {'role': 'user', 'id': 'requested'}, 'parts': [{'type': 'text', 'text': stack.turns()[0]['prompt']}]},
    ]}
    receipt.write_text(json.dumps(export))
    assert stack.run(config) == 1 and len(stack.turns()) == 1  # an earlier answer is not this turn's receipt
    if failed:
        answered = {'role': 'assistant', 'error': {'name': 'MessageAbortedError'}}
    export['messages'].append({'info': {**answered, 'parentID': 'requested'}, 'parts': [] if failed else answer})
    receipt.write_text(json.dumps(export))
    assert stack.run(config) == 0 and len(stack.turns()) == 1
    stored = json.loads(stack.center._connection.execute('SELECT report_json FROM repair_pull_leases').fetchone()[0])
    assert stored['outcome'] == ('not_done' if failed else 'done')
    if not failed:
        assert stack.center.get_incident(inc)['lifecycle']['verification_state'] == 'due'


class Clock:
    """Time that moves only when the runner sleeps or waits, so a long poll takes no real time."""

    def __init__(self, stop_after):
        self.now, self.stop_after = 1000.0, stop_after

    def time(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds
        if self.now > self.stop_after:
            raise KeyboardInterrupt


@pytest.mark.parametrize('heartbeat', [20, 59])
def test_full_loop_keeps_the_lease_between_polls_longer_than_the_lease(stack, monkeypatch, heartbeat):
    """lease 60, poll 90, wait 120 is a valid config: no gap between two heartbeats may outlive the lease."""
    clock = Clock(1000 + 6 * 90)
    path = stack.config(lease_seconds=60, heartbeat_seconds=heartbeat, poll_seconds=90, waited_seconds=120)
    folder = stack.tmp / 'state'
    folder.mkdir()
    (folder / 'test.turn.jsonl').write_text('')  # launched, no receipt: possibly submitted
    (folder / 'test.json').write_text(json.dumps({
        'phase': 'working', 'seed': 'seed', 'n': 1, 'key': 'k', 'job': {'job_id': 'job-1', 'kind': 'diagnosis'},
        'session_id': 'session-1', 'started': True, 'running': {'model': GPT0, 'reply': False, 'marker': 'm'}}))
    beats = []

    def heartbeat_call(self, *args, **kwargs):
        beats.append(clock.now)
        return 200, {}

    monkeypatch.setattr(runner.Api, 'heartbeat', heartbeat_call)
    monkeypatch.setattr(runner.time, 'sleep', clock.sleep)
    assert runner.main(['--project', 'test', '--config', str(path), '--state-dir', str(folder)]) == 130
    gaps = [later - earlier for earlier, later in zip(beats, beats[1:] + [clock.now])]
    assert clock.now > 1000 + 5 * 90 and max(gaps) < 60
    assert not stack.turns()


def test_rest_steps_cover_the_poll_and_beat_only_for_a_held_job():
    assert runner.rest_steps({'phase': 'idle'}, 90, 20) == [90]
    assert runner.rest_steps({'phase': 'working'}, 90, 20) == [20, 20, 20, 20, 10]
    assert runner.rest_steps({'phase': 'working'}, 10, 240) == [10]
    assert runner.rest_steps({'phase': 'reporting'}, 90, 59) == [59, 31]
    # A report the server refused waits for a person; it must not hold the lease for ever.
    assert runner.rest_steps({'phase': 'reporting', 'report_rejected': {}}, 90, 20) == [90]


def test_rest_forgets_a_job_that_is_no_longer_ours(tmp_path, monkeypatch):
    state = runner.State(tmp_path / 'state.json')
    state.update(phase='working', job={'job_id': 'job-1'}, key='k', session_id='s', started=True)
    monkeypatch.setattr(runner.time, 'sleep', lambda seconds: None)
    api = SimpleNamespace(heartbeat=lambda *args, **kwargs: (409, None))
    runner.rest({'heartbeat_seconds': 20, 'lease_seconds': 60, 'poll_seconds': 90,
                 'session_base_url': 'https://opencode.example'}, api, state)
    assert state['phase'] == 'idle' and 'job' not in state


def test_a_turn_stopped_before_launch_starts_once_after_a_restart(stack, monkeypatch):
    inc = incident(stack.center)
    stack.herder['up'] = False
    launch = runner.run_opencode

    def stopped(*args):
        raise KeyboardInterrupt  # after the turn was written down, before OpenCode was started

    monkeypatch.setattr(runner, 'run_opencode', stopped)
    assert stack.run() == 130 and not stack.turns()
    assert runner.State(stack.tmp / 'state' / 'test.json')['running']
    monkeypatch.setattr(runner, 'run_opencode', launch)
    assert stack.run() == 0
    turns = stack.turns()
    assert len(turns) == 1 and runner.CONTINUE_PROMPT not in turns[0]['prompt']
    assert source_check(stack.center, inc)['observed_state'] == 'healthy'


def test_a_reply_stopped_before_launch_is_sent_once_after_a_restart(stack, monkeypatch):
    incident(stack.center)
    stack.herder['up'] = False
    heartbeat, launch = runner.Api.heartbeat, runner.run_opencode

    def add_reply(self, *args, **kwargs):
        status, body = heartbeat(self, *args, **kwargs)
        if status == 200 and stack.turns():
            body['operator_replies'] = [{'id': 'reply', 'text': 'Fixture reply', 'at': 42}]
        return status, body

    def stopped(config, session, model, prompt, kill):
        if prompt.startswith(runner.REPLY_PROMPT):
            raise KeyboardInterrupt
        return launch(config, session, model, prompt, kill)

    monkeypatch.setattr(runner.Api, 'heartbeat', add_reply)
    monkeypatch.setattr(runner, 'run_opencode', stopped)
    assert stack.run() == 130 and len(stack.turns()) == 1
    monkeypatch.setattr(runner, 'run_opencode', launch)
    assert stack.run() == 0
    assert ['Fixture reply' in turn['prompt'] for turn in stack.turns()] == [False, True]


@pytest.mark.parametrize('content', ['', '{"type": "step_start"}\n'])
def test_a_turn_that_may_have_been_submitted_is_never_sent_again(stack, monkeypatch, content):
    incident(stack.center)
    stack.herder['up'] = False

    def cut_off(config, *args):
        config['_transcript'].write_text(content)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(runner, 'run_opencode', cut_off)
        assert stack.run() == 130
    assert stack.run() == 1 and not stack.turns()
    assert runner.State(stack.tmp / 'state' / 'test.json')['running']['status'] == 'reconciliation_pending'


def test_fresh_capacity_snapshot_wins_over_last_use(tmp_path):
    path = tmp_path / 'capacity.json'
    config = {'gpt': [[GPT0], [GPT1]], 'glm': [GLM], 'gpt_headroom_file': str(path),
              'gpt_headroom_max_age_seconds': 30}
    state = {'used': {'gpt1': 40}}

    def order(now):
        return [model for _, _, model in runner.candidates(config, state, True, now)]

    path.write_text(json.dumps({'fetched_at': 40, 'remaining_percent': {GPT0: 20, GPT1: 80}}))
    assert order(60) == [GPT1, GPT0, GLM]
    assert order(75) == [GPT0, GPT1, GLM]
    path.write_text(json.dumps({'fetched_at': 40, 'remaining_percent': {GPT0: 0, GPT1: 80}}))
    assert order(60) == [GPT1, GLM]


def test_permanent_reply_rejection_reports_the_saved_answer(stack, monkeypatch):
    inc = incident(stack.center)
    heartbeat = runner.Api.heartbeat

    def add_reply(self, *args, **kwargs):
        status, body = heartbeat(self, *args, **kwargs)
        if status == 200 and stack.turns():
            body['operator_replies'] = [{'id': 'reply', 'text': 'Fixture reply', 'at': 42}]
            monkeypatch.setenv('FAKE_OPENCODE_FAIL', '.*')
        return status, body

    monkeypatch.setattr(runner.Api, 'heartbeat', add_reply)
    state_path = stack.tmp / 'state' / 'test.json'
    for failure in range(1, runner.MAX_REPLY_FAILURES):
        assert stack.run() == 1
        state = runner.State(state_path)
        assert state['reply_failures'] == failure and state['pending_reply']['seen'] == ['reply']
    assert stack.run() == 0
    assert len(stack.turns()) == 1 + runner.MAX_REPLY_FAILURES
    stored = json.loads(stack.center._connection.execute('SELECT report_json FROM repair_pull_leases').fetchone()[0])
    assert stored['outcome'] == 'done' and 'Ответ владельца не обработан.' in stored['summary']
    assert stack.center.get_incident(inc)['lifecycle']['verification_state'] == 'due'
