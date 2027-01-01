'''Trusted native seam; the normal OpenCode CLI is not a native port.'''
import threading
import time

DENIED = 'Notice Place native start was not admitted; no other route will be tried.'
MAX_GRANT_MS = 1000


class Boundary:
    def __init__(self, api, job, session, instance, model, lost):
        self.api, self.job, self.session = api, job, session
        self.route, self.lost = (instance, model), lost
        self.denied, self.started = False, False
        self._account = None
        self._used = set()
        self._lock = threading.Lock()

    def invoke(self, invocation, instance, account, model, start_once):
        '''Invoke after all scheduling. start_once synchronously starts only this call.

        The trusted native port provides stable invocation IDs, including across
        replay. Every retry or tool-loop call goes through this method afresh.
        '''
        with self._lock:
            if (not self.denied and not self.lost.is_set() and (instance, model) == self.route
                    and isinstance(invocation, str) and invocation not in self._used
                    and isinstance(account, str) and '/' in account and all(account.split('/'))
                    and self._account in (None, account)):
                body = {'reference': self.job['native_admission'], 'session': self.session, 'invocation': invocation,
                        'instance': instance, 'account': account, 'model': model}
                started = time.monotonic()
                try:
                    status, reply = self.api.post(f"/v1/repair-jobs/{self.job['job_id']}/native-start", body)
                except (OSError, ValueError):
                    status, reply = 0, None
                if (status == 200 and isinstance(reply, dict) and reply.get('verdict') == 'allowed'
                        and reply.get('job_id') == self.job['job_id'] and reply.get('binding') == body
                        and type(ms := reply.get('valid_for_ms')) is int and 0 < ms <= MAX_GRANT_MS
                        and not self.lost.is_set() and time.monotonic() - started < ms / 1000):
                    self._used.add(invocation)
                    self._account = account
                    self.started = True
                    return start_once()
            self.denied = True
            return '', DENIED
