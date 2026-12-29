"""python/watch_queue.py with fake client and verifier: no server, no network."""
import runpy
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'python'))
import notify_center_client  # noqa: E402
from notify_center_client import consumer_lifecycle  # noqa: E402

SCRIPT = ROOT / 'python/watch_queue.py'


@pytest.fixture
def run(tmp_path, monkeypatch):
    queue = tmp_path / 'queue'
    queue.mkdir()
    for n in range(101):
        (queue / str(n)).touch()
    for key, value in dict(QUEUE=str(queue), CENTER='http://center.invalid', CHECK_TOKEN='check',
                           SIGNAL_TOKEN='signal', EPISODE='1000').items():
        monkeypatch.setenv(key, value)
    monkeypatch.chdir(tmp_path)
    sent = []

    class Client:
        def __init__(self, *_args):
            pass

        def emit(self, **event):
            sent.append(event)

    def pending(self, probe, **_kwargs):
        raise consumer_lifecycle.VerificationPending('old episode check needs reconciliation')

    monkeypatch.setattr(notify_center_client, 'NotificationCenterClient', Client)
    monkeypatch.setattr(consumer_lifecycle.SourceVerifier, 'tick', pending)
    clock = iter([2000.0, 2060.0])
    monkeypatch.setattr('time.time', lambda: next(clock))

    def once():
        runpy.run_path(str(SCRIPT), run_name='__main__')
        return sent[-1]
    return once


def test_pending_old_check_does_not_hide_a_new_failure(run, capsys):
    event = run()
    assert event['correlation_id'] == '1000'
    assert 'reconciliation' in capsys.readouterr().out


def test_each_measurement_has_its_own_key_and_time(run):
    first, second = run(), run()
    assert first['correlation_id'] == second['correlation_id'] == '1000'
    assert first['idempotency_key'] != second['idempotency_key']
    assert (first['observed_at'], second['observed_at']) == (2000.0, 2060.0)


def test_example_stays_short():
    assert len(SCRIPT.read_text().splitlines()) <= 25
