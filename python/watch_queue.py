"""Run periodically with a stable EPISODE for each outage."""
import time
from os import environ as env
from pathlib import Path
from notify_center_client import NotificationCenterClient
from notify_center_client.consumer_lifecycle import SourceVerifier, VerificationPending

def check(_request):
    count = len(list(Path(env['QUEUE']).iterdir()))
    return dict(observed_state='degraded' if count > 100 else 'healthy',
                evidence_refs=[f'queue depth: {count}'])

try:  # a pending check of an old episode must not hide a new failure
    SourceVerifier(env['CENTER'], env['CHECK_TOKEN'], 'queue', 'depth', 'worker', '.checks').tick(check)
except VerificationPending as error:
    print('source check waits for reconciliation:', error)
if check(None)['observed_state'] == 'degraded':
    episode, now = env['EPISODE'], time.time()  # EPISODE: persisted id of this outage
    NotificationCenterClient(env['CENTER'] + '/v1/events', env['SIGNAL_TOKEN']).emit(
        project='queue', severity='critical', title='Queue backlog', dedup_key='depth',
        event_type='health.degraded', source_id='depth', host_id='worker', signal_type='depth',
        problem_type='backlog', correlation_id=episode, observed_at=now,
        idempotency_key=f'depth:{episode}:{now}')  # one key per measurement
