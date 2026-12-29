"""A leftover setting of a retired route must not keep alarms from starting."""
import json

from notification_center.http_api import gptadmin_agent_jobs_from_environment


def test_jobs_that_the_repair_worker_pulls_are_left_out_with_a_warning(monkeypatch, capsys):
    route = {'url': 'https://gptadmin.example/hook', 'hmac_secret': 'fixture-secret-of-enough-length'}
    monkeypatch.setenv('NOTIFY_GPTADMIN_AGENT_JOBS_JSON', json.dumps(
        {'health-diagnosis': route, 'health-remediation': route, 'other-job': route}))
    assert list(gptadmin_agent_jobs_from_environment()) == ['other-job']
    said = capsys.readouterr().err
    assert 'health-diagnosis' in said and 'health-remediation' in said
    assert 'fixture-secret' not in said
