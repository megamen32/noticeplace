"""The reserve runner keeps its lease between polls, and tells a turn stopped before launch from one that
may have been submitted."""
import json
import threading
import time
from types import SimpleNamespace

import pytest

from notification_center import repair_direct as runner
from tests.test_repair_direct import GPT0, incident, source_check, stack  # noqa: F401  (stack is a fixture)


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


@pytest.mark.parametrize('heartbeat, latency', [(20, 0), (59, 0), (59, 2)])
def test_full_loop_keeps_the_lease_between_polls_longer_than_the_lease(stack, monkeypatch, heartbeat, latency):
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
        if not beats:
            # Unrelated threads in the same pytest worker may sleep at any point.
            before = clock.now
            sleeper = threading.Thread(target=lambda: time.sleep(0.001))
            sleeper.start()
            sleeper.join()
            assert clock.now == before
        beats.append(clock.now)
        clock.now += latency
        return 200, {}

    monkeypatch.setattr(runner.Api, 'heartbeat', heartbeat_call)
    # Replacing time.sleep itself would also advance the test clock in unrelated threads.
    monkeypatch.setattr(runner, 'time', SimpleNamespace(**(vars(time) | {'sleep': clock.sleep})))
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


def test_a_start_verdict_arriving_after_the_lease_cannot_launch(stack, monkeypatch):
    incident(stack.center)
    stack.herder['up'] = False
    clock = Clock(1100)
    actual = runner.Api.heartbeat

    def delayed(self, *args, **kwargs):
        answer = actual(self, *args, **kwargs)
        if kwargs.get('start'):
            clock.now += 61
        return answer

    monkeypatch.setattr(runner.time, 'monotonic', clock.time)
    monkeypatch.setattr(runner.Api, 'heartbeat', delayed)
    assert stack.run(stack.config(lease_seconds=60, heartbeat_seconds=20)) == 1
    assert not stack.turns()


def test_lease_expiring_while_preparing_launch_cannot_start(stack, monkeypatch):
    from notification_center import repair_direct_turn

    incident(stack.center)
    stack.herder['up'] = False
    clock = Clock(1100)
    actual = repair_direct_turn.sync_directory

    def delayed(path):
        actual(path)
        clock.now += 61

    monkeypatch.setattr(runner.time, 'monotonic', clock.time)
    monkeypatch.setattr(repair_direct_turn, 'sync_directory', delayed)
    assert stack.run(stack.config(lease_seconds=60, heartbeat_seconds=20)) == 1
    assert not stack.turns()
    assert not (stack.tmp / 'state' / 'test.turn.jsonl').exists()
