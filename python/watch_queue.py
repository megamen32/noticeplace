"""Run periodically with a stable EPISODE for each outage."""
from os import environ as env
from pathlib import Path
from time import time
from notify_center_client import NotificationCenterClient
from notify_center_client.consumer_lifecycle import SourceVerifier

def check(_request):
    count = len(list(Path(env['QUEUE']).iterdir()))
    return dict(observed_state='degraded' if count > 100 else 'healthy',
                evidence_refs=[f'queue depth: {count}'])

verifier = SourceVerifier(env['CENTER'], env['CHECK_TOKEN'], 'queue', 'depth', 'worker', '.checks')
verifier.tick(check)
if check(None)['observed_state'] == 'degraded':
    NotificationCenterClient(env['CENTER'] + '/v1/events', env['SIGNAL_TOKEN']).emit(
        project='queue', severity='critical', title='Queue backlog', dedup_key='depth',
        event_type='health.degraded', source_id='depth', host_id='worker', signal_type='depth',
        problem_type='backlog', correlation_id=env['EPISODE'], observed_at=time(),
        idempotency_key=env['EPISODE'])
