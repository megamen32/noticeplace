'''Black-box tests: isolated Notice Place, actual HTTP, and no model/provider.'''
import json
import threading
from types import SimpleNamespace

import pytest

from notification_center import repair_direct as runner
from notification_center import repair_direct_admission as native
from test_repair_direct import bans_of, incident, stack  # noqa: F401

SESSION = {'harness': 'opencode', 'id': 'session-fixture', 'base_url': 'https://opencode.example'}
INSTANCE = 'opencode-noticeplace-local'
MODEL = 'minimax-coding-plan/fixture'
ACCOUNT = 'gpt/pro100'


def claim(stack, key='native-1'):
    incident(stack.center)
    token = stack.token_file.read_text().strip()
    post = lambda path, body: stack.call(path, body, token)
    status, reply = post('/v1/repair-jobs/claim', {'request_key': key, 'native_admission': True})
    assert status == 200 and reply['job']['native_admission']
    return reply['job'], post


class FakePort:
    def __init__(self, before=lambda: None):
        self.calls = []
        self.before = before
        self.recoveries = []

    def invoke(self, gate, ordinal='i1', instance=INSTANCE, account=ACCOUNT, model=MODEL):
        self.before()  # any wait/dispatch queue is *before* the model boundary
        def start_once():
            self.calls.append(ordinal)
            return '{"outcome":"not_done","summary":"fake answer"}', None
        return gate(ordinal, instance, account, model, start_once)

    def run(self, session, model, prompt, gate):
        return self.invoke(gate, model=model)

    def readback(self, session, marker):
        self.recoveries.append(marker)
        return '', runner._UNCONFIRMED_TURN


def boundary(job, post):
    return native.Boundary(SimpleNamespace(post=post), job, SESSION, INSTANCE, MODEL, threading.Event())


def test_exact_native_invocation_allowed_once_and_durably_linked(stack):
    job, post = claim(stack)
    port = FakePort()
    gate = boundary(job, post)
    assert port.invoke(gate.invoke)[1] is None
    # A new process with a cleared in-memory gate still cannot replay i1.
    assert port.invoke(boundary(job, post).invoke)[1] == native.DENIED
    assert port.calls == ['i1']
    assert stack.center.latest_health_agent_session(job['incident']['id'])['session_id'] == SESSION['id']


@pytest.mark.parametrize('case', ['unknown', 'refused', 'expired_lease', 'expired_bans', 'expired_reply',
                                  'ambiguous', 'unavailable', 'wrong_account', 'other_claim', 'no_opt_in'])
def test_native_non_grants_are_terminal_zero_starts(stack, monkeypatch, case):
    job, post = claim(stack)
    center = stack.center
    if case in ('unknown', 'ambiguous', 'expired_bans', 'expired_lease'):
        with center._connection:
            if case == 'unknown':
                center._connection.execute('DELETE FROM herder_bans_copy')
            elif case == 'ambiguous':
                row = center._connection.execute('SELECT view_json FROM herder_bans_copy').fetchone()
                view = json.loads(row[0])
                view['accountPlaces']['gpt/ambiguous'] = [INSTANCE + '/minimax-coding-plan']
                center._connection.execute('UPDATE herder_bans_copy SET view_json=?', (json.dumps(view),))
            elif case == 'expired_bans':
                center._connection.execute('UPDATE herder_bans_copy SET fetched_at=0')
            else:
                center._connection.execute('UPDATE repair_pull_leases SET lease_until=0 WHERE delivery_id=?',
                                           (job['job_id'],))
    if case == 'refused':
        bans_of(center, exceptAccounts=[ACCOUNT])
    if case == 'unavailable':
        post = lambda *_: (0, None)
    if case == 'expired_reply':
        times = iter([100.0, 102.0])
        monkeypatch.setattr(native, 'time', SimpleNamespace(monotonic=lambda: next(times)))
    if case == 'other_claim':
        job = {**job, 'native_admission': 'f' * 32}
    if case == 'no_opt_in':
        with center._connection:
            center._connection.execute('DELETE FROM repair_native_claims')
    port = FakePort()
    gate = boundary(job, post)
    account = 'gpt/someone-else' if case == 'wrong_account' else ACCOUNT
    assert port.invoke(gate.invoke, account=account)[1] == native.DENIED
    # Restore current bans and try both a retry and a fallback: the denied gate is sealed.
    bans_of(center)
    assert port.invoke(gate.invoke, 'i2')[1] == native.DENIED
    assert port.invoke(gate.invoke, 'i3', model=MODEL + '-other')[1] == native.DENIED
    assert port.calls == []


@pytest.mark.parametrize('change', ['bans', 'lease'])
def test_waiting_native_call_rechecks_after_the_queue(stack, change):
    job, post = claim(stack)
    def after_queue():
        if change == 'bans':
            bans_of(stack.center, exceptAccounts=[ACCOUNT])
        else:
            with stack.center._connection:
                stack.center._connection.execute('UPDATE repair_pull_leases SET lease_until=0 WHERE delivery_id=?',
                                                 (job['job_id'],))
    port = FakePort(after_queue)
    gate = boundary(job, post)
    assert port.invoke(gate.invoke)[1] == native.DENIED
    assert port.calls == []
    bans_of(stack.center)
    # The server seals an authoritative refusal, not just this process's gate.
    assert FakePort().invoke(boundary(job, post).invoke, 'after-restart')[1] == native.DENIED


def test_admitted_native_loop_requires_fresh_grant_for_its_next_invocation(stack):
    job, post = claim(stack)
    gate = boundary(job, post)
    port = FakePort()
    assert port.invoke(gate.invoke)[1] is None
    bans_of(stack.center, exceptAccounts=[ACCOUNT])
    assert port.invoke(gate.invoke, 'second')[1] == native.DENIED
    assert port.calls == ['i1']


def test_guarded_direct_runner_neither_downgrades_nor_replays_after_restart(stack):
    job, _ = claim(stack)
    cfg = runner.load_config(stack.config(native_admission=True), 'test')
    api = runner.Api(cfg)
    state_path = stack.tmp / 'native-state.json'
    state = runner.State(state_path)
    state.update(phase='working', key=job['request_key'], job=job, session_id=SESSION['id'])
    state.save()
    assert runner._turn(cfg, state, SESSION, MODEL, 'fixture', threading.Event(),
                        api=api) == native.DENIED

    class CutPort(FakePort):
        def run(self, session, model, prompt, gate):
            # The work intent was persisted before entering the native port.
            raise KeyboardInterrupt

    cfg['_native_port'] = CutPort()
    with pytest.raises(KeyboardInterrupt):
        runner._turn(cfg, state, SESSION, MODEL, 'fixture', threading.Event(), api=api)

    cfg['_native_port'] = FakePort()
    # Even a changed user configuration cannot disable the persisted guard.
    cfg['native_admission'] = False
    reopened = runner.State(state_path)
    assert not runner._recover_turn(cfg, api, reopened, SESSION)
    assert reopened['running']['status'] == 'reconciliation_pending'
    assert cfg['_native_port'].calls == []
    assert len(cfg['_native_port'].recoveries) == 1
    assert stack.turns() == []


def test_guarded_recovery_reads_back_after_claim_refusal_and_keeps_pending_if_unknown(stack):
    job, _ = claim(stack)
    cfg = runner.load_config(stack.config(native_admission=True), 'test')
    cfg['_native_port'] = FakePort()
    api = runner.Api(cfg)
    state = runner.State(stack.tmp / 'refused-heartbeat-state.json')
    state.update(phase='working', key=job['request_key'], job=job, session_id=SESSION['id'],
                 running={'model': MODEL, 'reply': False, 'marker': 'stable-marker'}, started=True)
    state.save()
    api.heartbeat = lambda *args: (409, {})

    assert not runner._recover_turn(cfg, api, state, SESSION)
    assert cfg['_native_port'].recoveries == ['stable-marker']
    assert state['running']['status'] == 'reconciliation_pending'
    assert state['phase'] == 'working'


def test_guarded_recovery_handles_terminal_readback_error_after_claim_refusal(stack):
    job, _ = claim(stack)
    cfg = runner.load_config(stack.config(native_admission=True), 'test')
    class FailedReadbackPort(FakePort):
        def readback(self, session, marker):
            self.recoveries.append(marker)
            return '', 'OpenCode reported a failed or cancelled turn'
    cfg['_native_port'] = FailedReadbackPort()
    api = runner.Api(cfg)
    state = runner.State(stack.tmp / 'terminal-refused-heartbeat-state.json')
    state.update(phase='working', key=job['request_key'], job=job, session_id=SESSION['id'],
                 running={'model': MODEL, 'reply': False, 'marker': 'stable-marker'}, started=True)
    state.save()
    api.heartbeat = lambda *args: (409, {})

    assert not runner._recover_turn(cfg, api, state, SESSION)
    assert cfg['_native_port'].recoveries == ['stable-marker']
    assert state['phase'] == 'reporting'
    assert 'running' not in state
    assert state['answer']['outcome'] == 'not_done'
