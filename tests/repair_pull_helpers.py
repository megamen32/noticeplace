"""Test helper: what the pulled repair worker would claim right now."""
import itertools

from notification_center.repair_pull_store import authenticate, claim, issue_worker_token

_KEYS = itertools.count()


def pull(center, limit=20, projects=None, now=None, lease_seconds=600):
    """Claim up to limit pulled jobs with fresh request keys; return them."""
    projects = projects or sorted({row[0] for row in center._connection.execute('SELECT DISTINCT project FROM incidents')}) or ['none']
    worker = authenticate(center, issue_worker_token(center, f'test-worker-{next(_KEYS)}', projects))
    jobs = []
    for _ in range(limit):
        job = claim(center, worker, {'request_key': f'k{next(_KEYS)}', 'lease_seconds': lease_seconds}, now=now)
        if job is None:
            break
        jobs.append(job)
    return jobs
