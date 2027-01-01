"""HTTP edge of the pulled repair worker API: one token kind.

POST /v1/repair-jobs/claim
POST /v1/repair-jobs/claim-overdue   (a critical job nobody claimed for `waited_seconds`)
POST /v1/repair-jobs/{job_id}/heartbeat
POST /v1/repair-jobs/{job_id}/native-start
POST /v1/repair-jobs/{job_id}/report
"""
from __future__ import annotations

import re
from http import HTTPStatus
from typing import Any, Mapping

from . import repair_native_start as native
from . import repair_pull as rule
from . import repair_pull_store as store

PREFIX = '/v1/repair-jobs/'
_JOB = re.compile(r'/v1/repair-jobs/([A-Za-z0-9_.:-]{1,128})/(heartbeat|native-start|report)')


def handle(center, token: str, path: str, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    match = _JOB.fullmatch(path)
    if match is not None and match.group(2) == 'native-start':
        # Do not let worker revocation race between authentication and admission.
        with center._lock:
            return _handle(center, token, path, body)
    return _handle(center, token, path, body)


def _handle(center, token: str, path: str, body: Mapping[str, Any]) -> tuple[int, dict[str, Any]]:
    worker = store.authenticate(center, token)
    if worker is None:
        return HTTPStatus.UNAUTHORIZED, {'error': 'a repair worker token is required'}
    try:
        if path == PREFIX + 'claim':
            return HTTPStatus.OK, {'job': store.claim(center, worker, body)}
        if path == PREFIX + 'claim-overdue':
            # Its own path: a server without it answers 404 and hands out nothing. A field on
            # `claim` would be ignored there, and the reserve runner would take herder's jobs.
            return HTTPStatus.OK, {'job': store.claim(center, worker, body, waited=rule.waited_seconds(body))}
        match = _JOB.fullmatch(path)
        if match is None:
            return HTTPStatus.NOT_FOUND, {'error': 'not found'}
        call = {'heartbeat': store.heartbeat, 'report': store.report, 'native-start': native.admit}[match.group(2)]
        return HTTPStatus.OK, call(center, worker, match.group(1), body)
    except rule.Invalid as error:
        return HTTPStatus.BAD_REQUEST, {'error': str(error)}
    except store.Forbidden as error:
        return HTTPStatus.FORBIDDEN, {'error': str(error)}
    except store.NotFound as error:
        return HTTPStatus.NOT_FOUND, {'error': str(error)}
    except store.LeaseLost as error:
        return HTTPStatus.CONFLICT, {'error': str(error)}
