"""Durable, opt-in question calls using the existing Notice Place executor.

The transport must enforce consent and the deadline at the actual dial boundary,
and emit a call-bound confirmed answer. Ordinary transcripts are never answers.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
import logging
import os
import urllib.parse
import urllib.request
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from .core import ValidationError

PROTOCOL = 'noticeplace.question.v1'
PREFERENCE_PREFIX = 'question-phone:'
UNSUPPORTED_TIMEOUT = 3600
LOG = logging.getLogger(__name__)


def call_window(preferences, when):
    """Return admission and the exclusive UTC deadline; never infer a timezone."""
    try:
        if (preferences.get('enabled') is not True or preferences.get('muted') is True
                or not str(preferences.get('approval_ref') or '').strip() or when.tzinfo is None):
            return False, None
        zone = ZoneInfo(preferences['timezone'])
        days = preferences['weekdays']
        if (not isinstance(days, list) or not days
                or any(type(day) is not int or day not in range(7) for day in days)):
            return False, None
        start, end = [datetime.strptime(preferences[key], '%H:%M').time() for key in ('start', 'end')]
        if start >= end:
            return False, None
        local = when.astimezone(zone)
        if local.weekday() not in days or not start <= local.time().replace(tzinfo=None) < end:
            return False, None
        # Walking UTC minutes handles both occurrences of a folded local hour.
        cursor = when.astimezone(timezone.utc).replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(26 * 60):
            candidate = cursor.astimezone(zone)
            if candidate.weekday() not in days or not start <= candidate.time().replace(tzinfo=None) < end:
                return True, cursor.timestamp()
            cursor += timedelta(minutes=1)
    except (KeyError, ValueError, TypeError, ZoneInfoNotFoundError):
        pass
    return False, None


def _read_herder(path, body=None):
    """Read the already deployed loopback authority, with bounded JSON/SSE frames."""
    from .agent_job_helper import _herder_loopback_profile
    parsed = urllib.parse.urlsplit(_herder_loopback_profile()['url'])
    base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, '', '', ''))
    headers = {'Content-Type': 'application/json', 'Accept': 'application/json, text/event-stream'}
    token = os.environ.get('NOTIFY_HERDER_MCP_TOKEN', '')
    if token:
        headers['Authorization'] = 'Bearer ' + token
    request = urllib.request.Request(base + path, data=json.dumps(body).encode() if body else None, headers=headers)
    with urllib.request.urlopen(request, timeout=5) as response:
        raw = response.read(65_537)
    if len(raw) > 65_536:
        raise ValueError('authority response too large')
    if raw.startswith(b'event:') or raw.startswith(b'data:'):
        frames = [json.loads(line[5:]) for line in raw.splitlines() if line.startswith(b'data:')]
        if len(frames) != 1:
            raise ValueError('ambiguous authority response')
        return frames[0]
    return json.loads(raw)


def verified_source(request):
    """Verify the exact existing binding and a live, non-stopped native source."""
    try:
        envelope = _read_herder('/mcp', {'jsonrpc': '2.0', 'id': 'question-source', 'method': 'tools/call',
            'params': {'name': 'human_request_get', 'arguments': {'requestId': request['request_id']}}})
        binding = envelope['result']['structuredContent']['request']
        target = binding['target']
        if (binding['kind'] != 'user' or binding['status'] != 'pending'
                or target['harness'] != request['native_harness']
                or target['sessionId'] != request['native_session_id']
                or target['cwd'] != request['native_cwd']):
            return False
        harness, session = [urllib.parse.quote(request[key], safe='')
                            for key in ('native_harness', 'native_session_id')]
        native = _read_herder(f'/api/sessions/{harness}/{session}')['session']
        if (native['id'] != request['native_session_id'] or native['harness'] != request['native_harness']
                or native['cwd'] != request['native_cwd'] or native['status'] not in {'running', 'idle', 'needs_input'}):
            return False
        query = urllib.parse.urlencode({'harness': request['native_harness'], 'sessionId': request['native_session_id'],
                                       'cwd': request['native_cwd'], 'consume': '0'})
        return _read_herder('/api/coordination/context?' + query).get('humanStopHeld') is False
    except (OSError, ValueError, KeyError, TypeError):
        return False


class QuestionCalls:
    """One call attempt per request. Unknown or accepted attempts never redial."""

    def __init__(self, center, phone, *, guard=verified_source, complete=None, clock=None):
        self.center, self.phone, self.guard = center, phone, guard
        self.complete = complete
        self.clock = clock or (lambda: datetime.now(timezone.utc))

    def set_preferences(self, recipient, preferences):
        """Operator-only helper; never exposed through producer-controlled input."""
        if not recipient or len(recipient) > 80:
            raise ValidationError('question recipient is invalid')
        self.center.set_runtime_setting(PREFERENCE_PREFIX + recipient, json.dumps(preferences, ensure_ascii=False))

    def preferences(self, recipient):
        try:
            value = json.loads(self.center.get_runtime_setting(PREFERENCE_PREFIX + recipient, '{}'))
            return value if isinstance(value, dict) else {}
        except (ValueError, TypeError):
            return {}

    def receipt(self, request_id):
        with self.center._lock:
            row = self.center._connection.execute('SELECT * FROM question_phone_calls WHERE request_id=?', (request_id,)).fetchone()
        return dict(row) if row else {}

    def has_due(self):
        return self._due(self.clock().timestamp()) is not None

    def _due(self, now):
        with self.center._lock:
            return self.center._connection.execute(
                "SELECT * FROM question_phone_calls WHERE state IN ('queued','reconciliation_pending') "
                'AND next_attempt_at<=? ORDER BY next_attempt_at,created_at LIMIT 1', (now,)).fetchone()

    def _pending(self, request_id, reason):
        now = self.clock().timestamp()
        self._update(request_id, 'reconciliation_pending', reason, readback_started_at=now, next_attempt_at=now + 30)
        LOG.warning('Question call reconciliation_pending: %s', reason)

    def _readback(self, row, now):
        key = row['request_id']
        started = row['readback_started_at'] or now
        age = max(0, now - started)
        delay = min(900, max(30, age * 2))
        # Claim this read by moving its due time, so a crash cannot strand it.
        with self.center._lock, self.center._connection:
            claimed = self.center._connection.execute(
                "UPDATE question_phone_calls SET next_attempt_at=?,readback_started_at=? "
                "WHERE request_id=? AND state='reconciliation_pending' AND next_attempt_at=?",
                (now + delay, started, key, row['next_attempt_at'])).rowcount
        if claimed != 1:
            return False
        try:
            receipt = self.phone.question_readback(row['attempt_id'])
        except Exception:
            receipt = None
        if not isinstance(receipt, dict) or receipt.get('attempt_id') != row['attempt_id']:
            receipt = {}
        status = receipt.get('status')
        bound = receipt.get('protocol') == PROTOCOL and receipt.get('request_id') == key
        call_id = receipt.get('call_id')
        if bound and status == 'sent' and isinstance(call_id, str) and call_id.strip() and len(call_id) <= 128:
            self._update(key, 'sent', from_state='reconciliation_pending', call_id=call_id)
            return True
        if bound and status == 'never_admitted':
            self._update(key, 'not_called', 'never_admitted', from_state='reconciliation_pending')
            return False
        unsupported = status == 'readback_unsupported'
        if unsupported and age >= UNSUPPORTED_TIMEOUT:
            self._update(key, 'readback_unsupported', 'admission_unverified', from_state='reconciliation_pending')
            LOG.warning('Question call readback_unsupported; admission unverified, Telegram remains available')
            return False
        if unsupported:
            delay = min(delay, UNSUPPORTED_TIMEOUT - age)
        reason = 'readback_unsupported' if unsupported else 'admission_unverified'
        self._update(key, 'reconciliation_pending', reason, from_state='reconciliation_pending', next_attempt_at=now + delay)
        LOG.warning('Question call reconciliation_pending: %s; retry read in %.0fs', reason, delay)
        return False

    def _eligible(self, request, preferences):
        if (request['state'] != 'pending' or request.get('kind') != 'user'
                or request['mode'] not in {'question', 'choice'} or not request.get('native_session_id')
                or preferences.get('locale') != 'ru-RU'
                or preferences.get('target_ref') != 'agentcall.configured_owner'
                or preferences.get('actor') not in request['allowed_actors']):
            return False
        if request.get('incident_id'):
            incident = self.center.get_incident(request['incident_id'])
            if not incident or incident['state'] == 'resolved' or incident.get('notifications_muted'):
                return False
        return preferences.get('enabled') is True and preferences.get('muted') is not True

    def _update(self, request_id, state, reason='', *, from_state=None, **fields):
        allowed = {'call_id', 'deadline', 'actor', 'next_attempt_at', 'readback_started_at'}
        assert set(fields) <= allowed
        with self.center._lock, self.center._connection:
            values = {'state': state, 'reason': reason, **fields}
            self.center._connection.execute('UPDATE question_phone_calls SET ' + ','.join(key + '=?' for key in values)
                + ' WHERE request_id=?' + (' AND state=?' if from_state else ''),
                (*values.values(), request_id, *((from_state,) if from_state else ())))

    def run_once(self):
        """Run in the existing call executor; no timer, watcher or new process."""
        now = self.clock()
        row = self._due(now.timestamp())
        if row is None:
            return False
        if row['state'] == 'reconciliation_pending':
            return self._readback(row, now.timestamp())
        request_id = row['request_id']
        request = self.center.get_human_request_from_telegram(request_id)
        preferences = self.preferences(request['recipient'])
        if not self._eligible(request, preferences):
            self._update(request_id, 'fallback', 'not_authorized_or_pending', from_state='queued')
            return False
        allowed, deadline = call_window(preferences, now)
        if not allowed:
            self._update(request_id, 'queued', 'outside_approved_window', from_state='queued', next_attempt_at=now.timestamp() + 60)
            return False
        try:
            readiness = self.phone.question_readiness()
        except Exception:
            readiness = {}
        if (not isinstance(readiness, dict) or readiness.get('ready') is not True
                or readiness.get('dial_deadline') is not True or readiness.get('confirmed_answer') is not True):
            missing = 'userio_missing_dial_deadline_and_confirmed_answer'
            reason = missing if isinstance(readiness, dict) and readiness.get('reason') == missing else 'interactive_gateway_unavailable'
            self._update(request_id, 'fallback', reason, from_state='queued')
            return False
        if not self.guard(request):
            self._update(request_id, 'fallback', 'source_not_verified', from_state='queued')
            return False
        # Acquire the SQL writer fence before reserving; independent API replicas
        # cannot both win, and a crashed sender is never reclaimed automatically.
        with self.center._lock, self.center._connection:
            claimed = self.center._connection.execute("UPDATE question_phone_calls SET state='sending',deadline=?,actor=? "
                "WHERE request_id=? AND state='queued'", (deadline, preferences['actor'], request_id)).rowcount
        if claimed != 1:
            return False
        try:
            current = self.center.get_human_request_from_telegram(request_id)
            preferences = self.preferences(current['recipient'])
            allowed, deadline = call_window(preferences, self.clock())
            if (not allowed or not self._eligible(current, preferences) or not self.guard(current)
                    or preferences['actor'] != self.receipt(request_id)['actor']):
                self._update(request_id, 'fallback', 'final_admission_denied')
                return False
            attempt = self.receipt(request_id)['attempt_id']
            result = self.phone.question_call({
                'protocol': PROTOCOL, 'request_id': request_id, 'attempt_id': attempt,
                'not_after': deadline, 'locale': preferences['locale'], 'actor': preferences['actor'],
                'target_ref': preferences['target_ref'], 'question': current['message'], 'choices': current['choices'],
                'message': 'Здравствуйте, это служба уведомлений. ' + current['message'],
                'require_readback': True, 'require_confirmation': True,
            })
            if (not isinstance(result, dict) or result.get('ok') is not True
                    or result.get('protocol') != PROTOCOL or not isinstance(result.get('call_id'), str)
                    or not result['call_id'].strip() or len(result['call_id']) > 128):
                self._pending(request_id, 'invalid_native_receipt')
                return False
            self._update(request_id, 'active', call_id=result['call_id'], deadline=deadline)
            return True
        except Exception:
            # Do not copy provider errors: they may contain a number or transcript.
            self._pending(request_id, 'transport_unavailable_or_unknown')
            return False

    def handle_event(self, event):
        """Only the existing authenticated gateway stream may call this method.

        A future question-capable transport must emit structured receipts after
        playing the exact readback and hearing an explicit confirmation. Its
        ordinary STT text cannot call this path or become a canonical answer.
        """
        call_id = str(event.get('callId') or '')
        if not call_id:
            return False
        with self.center._lock:
            row = self.center._connection.execute("SELECT * FROM question_phone_calls WHERE call_id=? AND state IN ('active','sent')", (call_id,)).fetchone()
        if row is None:
            return False
        attempt = dict(row)
        request_id = attempt['request_id']
        if event.get('event') in {'ended', 'error', 'no_answer', 'voicemail'}:
            self._update(request_id, 'fallback', 'call_ended_without_answer', from_state=attempt['state'])
            return False
        if (event.get('event') != 'question_answer' or event.get('confirmed') is not True
                or event.get('readback') is not True or event.get('protocol') != PROTOCOL
                or event.get('request_id') != request_id or event.get('attempt_id') != attempt['attempt_id']
                or event.get('actor') != attempt['actor']
                or event.get('input_method') not in {'speech', 'dtmf'}):
            return False
        request = self.center.get_human_request_from_telegram(request_id)
        preferences = self.preferences(request['recipient'])
        if request['state'] != 'pending':
            reason = 'canonical_answer_already_resolved' if request['state'] == 'resolved' else 'request_withdrawn'
            self._update(request_id, 'fallback', reason, from_state=attempt['state'])
            return False
        if (not preferences.get('approval_ref') or not self._eligible(request, preferences) or preferences.get('actor') != attempt['actor']
                or not self.guard(request)):
            return False
        value = event.get('value')
        if not isinstance(value, str) or not value.strip() or len(value) > 500:
            return False
        if request['mode'] == 'choice' and value not in {choice['value'] for choice in request['choices']}:
            return False
        with self.center._lock, self.center._connection:
            claimed = self.center._connection.execute("UPDATE question_phone_calls SET state='confirming' WHERE request_id=? AND state IN ('active','sent')",
                                                       (request_id,)).rowcount
        if claimed != 1:
            return False
        try:
            if self.complete:
                result = self.complete(self.center, request, value, attempt['actor'], 'phone')
            else:
                from .http_api import complete_human_request
                result = complete_human_request(self.center, request, value, attempt['actor'], 'phone')
            accepted = result.get('accepted') is not False and result.get('state') == 'resolved' and result.get('value') == value
            self._update(request_id, 'completed' if accepted else 'fallback',
                         '' if accepted else 'canonical_answer_conflict', from_state='confirming')
            return accepted
        except Exception:
            # Completion is local: a provider delivery receipt cannot prove an answer.
            current = self.center.get_human_request_from_telegram(request_id)
            saved = current['state'] == 'resolved' and current['response_value'] == value and current['response_actor'] == attempt['actor']
            self._update(request_id, 'completed' if saved else 'fallback', '' if saved else 'completion_unconfirmed', from_state='confirming')
            return False
