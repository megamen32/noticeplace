"""Signed, idempotent GPTAdmin webhook adapter for allowlisted agent jobs."""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import socket
import time
from datetime import datetime
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable, Mapping

from .health_workflow import HEALTH_EXECUTION_PROFILE, bounded_health_execution, sanitize_bounded_text
from .source_gate import source_chain


_INCIDENT_FIELDS = ("id", "project", "severity", "title", "body", "dedup_key", "occurrences")
_INCIDENT_LIMITS = {"id": 128, "project": 128, "severity": 32, "title": 500, "body": 3000, "dedup_key": 500, "occurrences": 32}
_TERMINAL_STATES = {"completed", "failed"}
_RESPONSE_LIMIT = 64 * 1024
_HEALTH_EXECUTION_PROFILE = HEALTH_EXECUTION_PROFILE


class GptAdminAdmissionUnavailable(RuntimeError):
    """The Hub did not durably accept the job, so a fallback is still safe."""


class GptAdminAdmissionUncertain(RuntimeError):
    """Submission may have been accepted; reconcile without retry or fallback."""


def admission_definitely_rejected(error: BaseException, receipt: Any = None) -> bool:
    """Classify evidence, never exception text, as safe pre-admission failure."""
    cause = error.__cause__ or error
    if isinstance(cause, urllib.error.HTTPError):
        if cause.code in (400, 401, 403, 404, 405, 413, 415, 422, 429):
            return True
        # Hub drain explicitly proves no execution. A generic proxy 503 does not.
        return (cause.code == 503 and isinstance(receipt, Mapping)
                and receipt.get('executed') is False and receipt.get('retryable') is True)
    if isinstance(cause, urllib.error.URLError):
        return isinstance(cause.reason, (ConnectionRefusedError, socket.gaierror))
    return False


def admission_job_id(receipt: Mapping[str, Any]) -> str | None:
    """A success-shaped response is usable only with a typed durable identity."""
    job_id = receipt.get('job_id')
    if (isinstance(job_id, str) and job_id.strip()
            and receipt.get('status') in ('accepted', 'running', 'completed', 'failed')):
        return job_id.strip()
    return None


def _agent_job_event(job_id: str, payload: Mapping[str, Any], delivery_key: str = "") -> dict[str, Any]:
    """Build the bounded helper event shared by Hub and direct execution."""
    incident = payload.get("incident")
    if not isinstance(incident, dict):
        raise RuntimeError("GPTAdmin agent job payload is missing incident telemetry")
    bounded_incident = {
        field: sanitize_bounded_text(
            str(incident.get(field) if incident.get(field) is not None else ""),
            _INCIDENT_LIMITS[field],
        )
        for field in _INCIDENT_FIELDS
    }
    if incident.get('consumer_id') is not None:
        bounded_incident['consumer_id'] = sanitize_bounded_text(incident['consumer_id'], 128)
    lifecycle = incident.get('lifecycle') if isinstance(incident.get('lifecycle'), Mapping) else {}
    group = lifecycle.get('group') if isinstance(lifecycle.get('group'), Mapping) else {}
    if group:
        bounded_incident['lifecycle'] = {'group': {
            key: sanitize_bounded_text(group.get(key), 256)
            for key in ('consumer_id', 'problem_type') if group.get(key) is not None}}
    event: dict[str, Any] = {"schema": "notify.agent-job.v1", "job_id": job_id, "incident": bounded_incident}
    instruction = payload.get("operator_instruction")
    if job_id == "health-diagnosis" and isinstance(instruction, str) and instruction:
        event["operator_instruction"] = instruction
    if delivery_key:
        event['attempt_id'] = 'np-attempt:' + hashlib.sha256((job_id + ':' + delivery_key).encode()).hexdigest()
    target = payload.get('target')
    if isinstance(target, Mapping) and 'source_check_continuation' in target:
        if not delivery_key:
            raise RuntimeError('source-check continuation requires its server delivery key')
        from .agent_job_helper import _source_check_continuation
        event['source_check_continuation'] = _source_check_continuation(
            target['source_check_continuation'], str(incident.get('id') or ''))
    health_context = payload.get("health_context")
    if isinstance(health_context, dict):
        bounded_health: dict[str, Any] = {
            "incident_context": {
                key: sanitize_bounded_text(incident[key], limit)
                for key, limit in {"producer": 128, "plugin": 128, "event_type": 128,
                                   "created_at": 40, "updated_at": 40, "state": 32}.items()
                if incident.get(key) is not None
            },
            "source_sessions": source_chain(health_context.get("source_sessions")),
            "source_id": _safe_health_ref(health_context.get("source_id")),
            "host_id": _safe_health_ref(health_context.get("host_id")),
            "signal_type": _safe_health_ref(health_context.get("signal_type"), 64),
            "correlation_id": _safe_health_ref(health_context.get("correlation_id")),
            "source_fingerprint": _safe_health_ref(health_context.get("source_fingerprint")),
            "service": _safe_health_ref(health_context.get("service")),
            "evidence_refs": [_safe_health_ref(ref, 512) for ref in health_context.get("evidence_refs", [])[:16]] if isinstance(health_context.get("evidence_refs"), list) else [],
            "trace_refs": [_safe_health_ref(ref) for ref in health_context.get("trace_refs", [])[:16]] if isinstance(health_context.get("trace_refs"), list) else [],
        }
        if isinstance(health_context.get('notification_review_required'), bool):
            bounded_health['notification_review_required'] = health_context['notification_review_required']
        from .incident_session_policy import normalize_policy
        bounded_health['incident_session_policy'] = normalize_policy(health_context.get('incident_session_policy'))
        from .incident_skills import skill_policy
        bounded_health['incident_skill_policy'] = skill_policy(health_context.get('incident_skill_policy'))
        bounded_health['classifier_enabled'] = health_context.get('classifier_enabled') is True
        from .source_context import context_for_delivery
        bounded_health['source_context'] = context_for_delivery(health_context.get('source_context'))
        incident_model = str(health_context.get("incident_model") or "").strip()
        if incident_model:
            # The operator's selected route travels only inside the signed
            # health context; the launch path validates it again.
            bounded_health["incident_model"] = incident_model[:128]
        plans = payload.get("health_plans")
        if isinstance(plans, list):
            bounded_health["plans"] = [
                {key: _safe_health_ref(plan.get(key), 64 if key in {"plan_id", "step"} else 256)
                 for key in ("plan_id", "title", "summary", "step")}
                for plan in plans[:3] if isinstance(plan, dict)
            ]
        selection = payload.get("health_selection")
        if isinstance(selection, Mapping):
            execution = selection.get("execution")
            bounded_health["selection"] = {
                "plan_id": _safe_health_ref(selection.get("plan_id"), 64),
                "actor": _safe_health_ref(selection.get("actor"), 128),
                "execution": _bounded_health_execution(execution),
            }
        event["health"] = bounded_health
        if bounded_health["correlation_id"]:
            event["correlation_id"] = bounded_health["correlation_id"]
        if bounded_health["trace_refs"]:
            event["trace_refs"] = bounded_health["trace_refs"]
    return event


def direct_diagnosis_identity(payload: Mapping[str, Any], delivery_key: str) -> dict[str, str]:
    """Stable operation identity before crossing the Herder boundary."""
    from .agent_job_helper import _operation_id
    event = _agent_job_event('health-diagnosis', payload, delivery_key)
    incident = event['incident']
    if not incident.get('id') or not incident.get('project'):
        raise RuntimeError('diagnosis requires an incident and project')
    return {'project': incident['project'], 'operation_id': _operation_id(event, 'health-diagnosis')}


def direct_diagnosis_readback(identity: Mapping[str, Any], previous: Mapping[str, Any], response: Any) -> dict[str, Any]:
    """Accept only an exact, authoritative operation and session readback."""
    pending = {'outcome': 'reconciliation_pending', 'status': 'unknown'}
    if not isinstance(response, dict) or response.get('schema_version') != 1:
        return pending
    if (response.get('canonical_project_key') != identity['project']
            or response.get('operation_id') != identity['operation_id']):
        return pending
    evidence = response.get('evidence')
    if (response.get('source') == 'durable-attempt-log' and response.get('admission_state') == 'not_started'
            and response.get('execution_state') == 'unknown' and isinstance(evidence, list) and len(evidence) == 1
            and isinstance(evidence[0], dict) and evidence[0].get('harness') == 'opencode'
            and evidence[0].get('outcome') == 'pre_admission_rejected'
            and evidence[0].get('inputId') == 'herder-launch:opencode:' + identity['operation_id']
            and evidence[0].get('delivery') == 'not_attempted' and evidence[0].get('created') is False
            and all(isinstance(evidence[0].get(key), str) and evidence[0][key].strip() for key in ('at', 'atCompleted'))
            and not any(key in response for key in ('session', 'core_session_ref', 'result', 'error'))
            and not any(key in evidence[0] for key in ('sessionId', 'session_id', 'core_session_ref', 'result', 'error'))
            and not any(previous.get(key) for key in ('session_id', 'core_session_ref', 'session'))):
        return {'outcome': 'failed', 'status': 'admission_failed',
                'admission_failure': {'reason': 'pre_admission_rejected'}}
    if response.get('admission_state') != 'admitted':
        return pending
    session = response.get('session')
    if not isinstance(session, dict) or not isinstance(session.get('id'), str) or not session['id'] or session.get('harness') != 'opencode':
        return pending
    if previous.get('session_id') and previous['session_id'] != session['id']:
        return pending
    if previous.get('harness') and previous['harness'] != session['harness']:
        return pending
    receipt = {**previous, **identity, 'session_id': session['id'], 'harness': session['harness']}
    state = response.get('execution_state')
    if state == 'running':
        return {**pending, 'status': 'running', 'agent_receipt': receipt}
    field = {'succeeded': 'result', 'failed': 'error'}.get(state)
    if field and isinstance(response.get(field), dict) and response[field]:
        return {'outcome': 'sent' if state == 'succeeded' else 'failed', 'status': state,
                'agent_receipt': receipt, field: response[field]}
    return {**pending, 'agent_receipt': receipt}


def direct_diagnosis_local_error(error: Exception) -> dict[str, str]:
    """Use fixed labels only; exception messages can contain credentials."""
    names = set()
    trace = error.__traceback__
    while trace is not None:
        names.add(trace.tb_frame.f_code.co_name)
        trace = trace.tb_next
    components = (('_load_health_callback', 'callback'), ('_validate_profile', 'profile'),
                  ('protected_launch_token', 'launch_credential'), ('source_launch_fields', 'source_context'))
    component = next((label for name, label in components if name in names), 'local')
    error_type = type(error).__name__ if type(error) in (RuntimeError, ValueError, TypeError, OSError, PermissionError, FileNotFoundError, TimeoutError) else 'OtherError'
    return {'stage': 'pre_request', 'error': 'local_failure', 'component': component, 'error_type': error_type}


def direct_diagnosis_transport_error(error: Exception) -> bool:
    while error is not None:
        if isinstance(error, (OSError, urllib.error.URLError, TimeoutError)):
            return True
        error = error.__cause__
    return False


class DirectHealthDiagnosisAdapter:
    job_id = 'health-diagnosis'

    def send_with_progress(self, payload: dict[str, Any], idempotency_key: str,
                           progress_callback: Callable[[Mapping[str, Any]], None] | None = None) -> dict[str, Any]:
        from .agent_job_helper import default_profile_path, protected_launch_token, run_profile
        event = _agent_job_event(self.job_id, payload, idempotency_key)
        identity = direct_diagnosis_identity(payload, idempotency_key)
        result = {'job_id': 'direct-agent-herder', 'route_id': 'noticeplace-direct-health-diagnosis',
                  'status': 'unknown', 'agent_receipt': identity}
        if progress_callback is not None:
            progress_callback(result)
        def admitted(session: Mapping[str, Any]) -> None:
            result.update(status='running', agent_receipt={**identity, **session})
            if progress_callback is not None:
                progress_callback(result)

        request_state: dict[str, Any] = {}

        def runner(request: urllib.request.Request, **options: Any) -> Any:
            path = urllib.parse.urlsplit(request.full_url).path
            admission = request.get_method() == 'POST' and (path == '/api/automation/project-launch' or path.endswith('/resume'))
            if admission:
                request_state['started'] = True
            try:
                response = urllib.request.urlopen(request, **options)
            except urllib.error.HTTPError as error:
                if admission:
                    request_state['http_status'] = error.code
                raise
            if admission:
                request_state['response_received'] = True
            return response

        try:
            config_path = default_profile_path()
            profile = {'url': os.environ.get('NOTIFY_HEALTH_DIAGNOSIS_URL', 'http://127.0.0.1:18787/api/sessions/new-or-resume'),
                       'name': 'health_diagnosis_direct', 'harness': HEALTH_EXECUTION_PROFILE['runtime'],
                       'cwd': os.environ.get('NOTIFY_HEALTH_DIAGNOSIS_CWD', '/home/roomhacker/ServersAdministartion'),
                       'mode': 'queue', 'instruction': 'Investigate the incident.', 'model': '',
                       'health_launch_token': protected_launch_token(self.job_id, config_path)}
            receipt = run_profile(self.job_id, event, config_path, runner=runner, profile_override=profile,
                                  session_callback=admitted, admission_only=True)
        except Exception as error:
            result['status'] = 'unknown'
            if isinstance(request_state.get('http_status'), int) and 100 <= request_state['http_status'] <= 599:
                result['diagnostic'] = {'stage': 'request', 'error': 'http_rejection', 'http_status': request_state['http_status']}
            elif request_state.get('started') and (not request_state.get('response_received') or direct_diagnosis_transport_error(error)):
                result['diagnostic'] = {'stage': 'request', 'error': 'transport_uncertain'}
            elif request_state.get('response_received'):
                result['diagnostic'] = {'stage': 'response', 'error': 'response_or_processing_failed'}
            else:
                result['diagnostic'] = direct_diagnosis_local_error(error)
            return result
        if receipt.get('admission') == 'not_attempted':
            reason = receipt.get('reason')
            error = {'herder_owner_state_unknown': 'owner_state_unavailable',
                     'herder_owner_stop': 'owner_stopped'}.get(reason, 'admission_not_attempted')
            result['diagnostic'] = {'stage': 'pre_request', 'error': error}
        return {**result, 'status': 'running' if receipt.get('status') == 'running' else 'unknown',
                'agent_receipt': {**identity, **receipt}}

    def send(self, payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        return self.send_with_progress(payload, idempotency_key)

    def reconcile(self, payload: dict[str, Any], idempotency_key: str, previous: Mapping[str, Any]) -> dict[str, Any]:
        from .agent_job_helper import default_profile_path, protected_launch_token
        identity = direct_diagnosis_identity(payload, idempotency_key)
        receipt = previous.get('agent_receipt')
        if not isinstance(receipt, Mapping) or any(receipt.get(k) != v for k, v in identity.items()):
            return {'outcome': 'reconciliation_pending', 'status': 'unknown'}
        canonical = identity['project']
        if (not canonical.startswith('/') or canonical.startswith('//') or os.path.normpath(canonical) != canonical
                or (receipt.get('canonical_project_key') and receipt['canonical_project_key'] != canonical)):
            return {'outcome': 'reconciliation_pending', 'status': 'unknown'}
        parsed = urllib.parse.urlsplit(os.environ.get('NOTIFY_HEALTH_DIAGNOSIS_URL', 'http://127.0.0.1:18787/api/sessions/new-or-resume'))
        base = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, '', '', ''))
        token = protected_launch_token(self.job_id, default_profile_path())
        if not token:
            return {'outcome': 'reconciliation_pending', 'status': 'unknown'}
        headers = {'Accept': 'application/json', 'Authorization': f'Bearer {token}'}
        try:
            query = urllib.parse.urlencode({'project': canonical, 'operation_id': identity['operation_id']})
            request = urllib.request.Request(f'{base}/api/automation/project-launch?{query}', headers=headers)
            with urllib.request.urlopen(request, timeout=10) as response:
                body = response.read(_RESPONSE_LIMIT + 1)
            if len(body) > _RESPONSE_LIMIT:
                raise ValueError('oversized response')
            data = json.loads(body)
        except (OSError, ValueError):
            return {'outcome': 'reconciliation_pending', 'status': 'unknown'}
        result = direct_diagnosis_readback({**identity, 'project': canonical}, receipt, data)
        if 'agent_receipt' in result:
            result['agent_receipt']['project'] = identity['project']
            result['agent_receipt']['canonical_project_key'] = canonical
        return result


class DirectHealthRemediationAdapter:
    """Run the existing helper locally, bypassing GPTAdmin Hub for remediation."""

    job_id = "health-remediation"

    def __init__(self, config_path: Path | None = None, runner: Any = urllib.request.urlopen) -> None:
        self._config_path = config_path
        self._runner = runner

    def send(self, payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        return self.send_with_progress(payload, idempotency_key)

    def send_with_progress(
        self,
        payload: dict[str, Any],
        idempotency_key: str,
        progress_callback: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        if not idempotency_key.strip() or len(idempotency_key) > 512:
            raise RuntimeError("direct health remediation requires a bounded idempotency key")
        from .agent_job_helper import (default_profile_path, post_health_session_started, protected_launch_token,
                                       run_profile)
        started_at = time.monotonic()
        config_path = self._config_path or default_profile_path()
        direct_profile = {
            "url": os.environ.get("NOTIFY_HEALTH_REMEDIATION_URL", "http://127.0.0.1:18787/api/sessions/new-or-resume"),
            "harness": HEALTH_EXECUTION_PROFILE["runtime"],
            "name": "health_remediation_direct_v2",
            "cwd": os.environ.get("NOTIFY_HEALTH_REMEDIATION_CWD", "/home/roomhacker/ServersAdministartion"),
            # Return the durable session id immediately. NoticePlace owns the
            # longer remediation polling window below.
            "mode": "queue",
            "instruction": "Выполни только выбранный план устранения инцидента и сообщай полезный прогресс. Пользовательские объяснения пиши по-русски. Последним сообщением верни только JSON: {\"status\":\"completed\",\"plan_id\":\"<selected>\",\"step\":\"<done>\",\"observed_state\":\"healthy|degraded|unknown\",\"verification_id\":\"<id>\",\"source_id\":\"<id>\",\"source_fingerprint\":\"<fingerprint>\",\"verifier_id\":\"<distinct id>\",\"evidence_refs\":[\"<ref>\"],\"trace_refs\":[\"<ref>\"]}. Для плана observe допустим observed_state=unknown с непустым evidence_refs без выдуманных verification_id, source_fingerprint и verifier_id; такой результат не закрывает инцидент.",
            "model": "",
            "reasoning": HEALTH_EXECUTION_PROFILE["reasoning"],
            "topic": "health",
            "poll_seconds": os.environ.get("NOTIFY_HEALTH_REMEDIATION_POLL_SECONDS", "1"),
            "remediation_timeout_seconds": os.environ.get("NOTIFY_HEALTH_REMEDIATION_TIMEOUT_SECONDS", "1200"),
            # The direct route reuses the same protected field as the Hub
            # route. The value stays inside the launch request and never
            # reaches a receipt, a log line or an error message.
            "health_launch_token": protected_launch_token(self.job_id, config_path),
        }
        receipt = run_profile(
            self.job_id,
            _agent_job_event(self.job_id, payload, idempotency_key),
            config_path,
            runner=self._runner,
            profile_override=direct_profile,
            session_callback=(
                (lambda session: progress_callback({"agent_session": dict(session)}))
                if progress_callback is not None
                else (lambda session: post_health_session_started(_agent_job_event(self.job_id, payload, idempotency_key), session))
            ),
        )
        if receipt.get("status") == "source_blocked":
            return {"job_id": "direct-agent-herder", "route_id": "noticeplace-direct-health-remediation",
                    "status": "completed", "agent_receipt": receipt}
        if progress_callback is not None:
            progress_callback({"status": "completed", "agent_receipt": receipt})
        return {
            "job_id": "direct-agent-herder",
            "route_id": "noticeplace-direct-health-remediation",
            "status": "completed",
            "agent_receipt": receipt,
            "elapsed_ms": max(0, int((time.monotonic() - started_at) * 1000)),
            "supervision": {
                "state": "terminal",
                "useful_progress": receipt.get("useful_progress") is True,
                "progress_fingerprint": _safe_health_ref(receipt.get("progress_fingerprint"), 128),
                "evidence_refs": receipt.get("evidence_refs", [])[:16],
            },
        }


class DurableHealthRemediationAdapter:
    """Prefer GPTAdmin durability and fall back only before durable admission."""

    job_id = "health-remediation"

    def __init__(self, primary: Any, fallback: Any) -> None:
        self.primary = primary
        self.fallback = fallback

    def send(self, payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        return self.send_with_progress(payload, idempotency_key)

    def send_with_progress(
        self,
        payload: dict[str, Any],
        idempotency_key: str,
        progress_callback: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        try:
            return self.primary.send_with_progress(payload, idempotency_key, progress_callback)
        except GptAdminAdmissionUnavailable:
            return self.fallback.send_with_progress(payload, idempotency_key, progress_callback)


def _safe_health_ref(value: Any, limit: int = 128) -> str:
    return sanitize_bounded_text(value, limit)


def _bounded_health_execution(value: Any) -> dict[str, str]:
    try:
        return bounded_health_execution(value)
    except Exception as error:
        raise RuntimeError("health remediation request has an unsupported execution profile") from error


def _is_useful_progress_entry(item: Mapping[str, Any]) -> bool:
    """Require evidence for useful work and reject heartbeat-only labels."""
    if item.get("useful_progress") is not True:
        return False
    step = _safe_health_ref(item.get("step"), 128).strip().lower()
    evidence_refs = item.get("evidence_refs")
    has_evidence = isinstance(evidence_refs, list) and any(
        _safe_health_ref(ref, 128).strip() for ref in evidence_refs[:16]
    )
    return not (step in {"heartbeat", "keepalive", "heartbeat-only"} and not has_evidence)


class HealthProgressSupervisor:
    """Classify useful work from durable receipts, ignoring heartbeat-only entries."""

    def __init__(self, stale_after_seconds: float = 120, now: Callable[[], float] = time.time) -> None:
        self._stale_after_seconds = max(1, float(stale_after_seconds))
        self._now = now

    def observe(self, job: Mapping[str, Any]) -> dict[str, Any]:
        status = str(job.get("status") or "unknown")
        progress = job.get("progress")
        entries = [item for item in progress if isinstance(item, Mapping)] if isinstance(progress, list) else []
        useful = [item for item in entries if _is_useful_progress_entry(item)]
        if status in _TERMINAL_STATES:
            state = "terminal"
        elif not useful:
            state = "waiting"
        else:
            latest = useful[-1]
            received_at = latest.get("received_at")
            try:
                if isinstance(received_at, (int, float)):
                    age = max(0.0, self._now() - float(received_at))
                else:
                    parsed = str(received_at or "").replace("Z", "+00:00")
                    age = max(0.0, self._now() - datetime.fromisoformat(parsed).timestamp()) if parsed else float("inf")
            except (TypeError, ValueError, OverflowError):
                age = float("inf")
            state = "stalled" if age > self._stale_after_seconds else "progressing"
        latest = useful[-1] if useful else {}
        return {
            "state": state,
            "useful_progress": bool(useful),
            "last_useful_at": latest.get("received_at"),
            "progress_fingerprint": _safe_health_ref(latest.get("fingerprint")),
            "evidence_refs": [_safe_health_ref(ref) for ref in latest.get("evidence_refs", [])[:16]] if isinstance(latest.get("evidence_refs"), list) else [],
        }


class GptAdminAgentJobAdapter:
    """Submit one fixed job route and follow its durable result to completion."""

    def __init__(
        self,
        job_id: str,
        url: str,
        hmac_secret: str,
        timeout_seconds: float = 90,
        poll_interval_seconds: float = 1,
        stale_progress_seconds: float = 120,
        runner: Any = urllib.request.urlopen,
        now: Callable[[], float] = time.time,
        sleeper: Callable[[float], None] = time.sleep,
    ) -> None:
        self.job_id = job_id.strip()
        self._url = url.strip()
        self._secret = hmac_secret.strip()
        self._timeout_seconds = max(1, float(timeout_seconds))
        self._poll_interval_seconds = max(0, float(poll_interval_seconds))
        self._supervisor = HealthProgressSupervisor(stale_progress_seconds, now)
        self._runner = runner
        self._now = now
        self._sleeper = sleeper
        self._validate_config()

    def _validate_config(self) -> None:
        if not self.job_id or any(character not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for character in self.job_id):
            raise RuntimeError("GPTAdmin agent job id must be a safe non-empty identifier")
        parsed = urllib.parse.urlsplit(self._url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc or not parsed.path.startswith("/webhooks/v1/"):
            raise RuntimeError("GPTAdmin agent job URL must be an http(s) webhook route")
        if parsed.scheme != "https" and parsed.hostname not in ("127.0.0.1", "::1", "localhost"):
            raise RuntimeError("GPTAdmin agent job URL must use HTTPS unless it is loopback")
        if not self._secret:
            raise RuntimeError("GPTAdmin agent job HMAC secret is required")

    def _signed_request(self, url: str, method: str, body: bytes = b"", idempotency_key: str = "") -> urllib.request.Request:
        timestamp = str(int(self._now()))
        parsed = urllib.parse.urlsplit(url)
        canonical = "\n".join((
            method.upper(),
            parsed.path or "/",
            timestamp,
            idempotency_key,
            hashlib.sha256(body).hexdigest(),
        )).encode()
        signature = "sha256=" + hmac.new(self._secret.encode(), canonical, hashlib.sha256).hexdigest()
        headers = {
            "Accept": "application/json",
            "X-Webhook-Timestamp": timestamp,
            "X-Webhook-Signature": signature,
        }
        if body:
            headers["Content-Type"] = "application/json"
        if idempotency_key:
            headers["Idempotency-Key"] = idempotency_key
        return urllib.request.Request(url, data=body if method == "POST" else None, headers=headers, method=method)

    @staticmethod
    def _read_json(response: Any) -> dict[str, Any]:
        if not 200 <= int(response.status) < 300:
            raise RuntimeError(f"GPTAdmin agent job returned HTTP {response.status}")
        body = response.read(_RESPONSE_LIMIT + 1)
        if len(body) > _RESPONSE_LIMIT:
            raise RuntimeError("GPTAdmin agent job response exceeds 65536 bytes")
        try:
            result = json.loads(body)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise RuntimeError("GPTAdmin agent job returned invalid JSON") from error
        if not isinstance(result, dict):
            raise RuntimeError("GPTAdmin agent job response must be an object")
        return result

    @staticmethod
    def _bounded_agent_receipt(job: dict[str, Any]) -> dict[str, Any]:
        """Extract only helper-owned receipt fields from known ShellMCP shapes."""
        result = job.get("result")
        candidates: list[Any] = [result]
        if isinstance(result, dict):
            response = result.get("response")
            candidates.append(response)
            for container in (result, response):
                if not isinstance(container, dict):
                    continue
                nested_receipt = container.get("agent_receipt")
                if isinstance(nested_receipt, dict):
                    candidates.append(nested_receipt)
                structured = container.get("structuredContent")
                if isinstance(structured, dict):
                    candidates.append(structured.get("result"))
        parsed_stdout: dict[str, Any] | None = None

        def explicit_prelaunch_negative(candidate: Mapping[str, Any]) -> bool:
            from .prelaunch_receipt import valid_prelaunch_negative
            return job.get('status') == 'completed' and valid_prelaunch_negative(candidate)

        def looks_like_receipt(candidate: Mapping[str, Any]) -> bool:
            return bool(
                explicit_prelaunch_negative(candidate)
                or str(candidate.get("session_id") or candidate.get("sessionId") or "")
                or (
                    str(candidate.get("plan_id") or "")
                    and str(candidate.get("observed_state") or candidate.get("verification_id") or "")
                )
            )

        for candidate in candidates:
            if not isinstance(candidate, dict):
                continue
            if looks_like_receipt(candidate):
                parsed_stdout = candidate
                break
            stdout = candidate.get("stdout")
            if isinstance(stdout, str):
                for line in reversed([part for part in stdout.splitlines() if part.strip()]):
                    try:
                        decoded = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(decoded, dict) and looks_like_receipt(decoded):
                        parsed_stdout = decoded
                        break
            if parsed_stdout is not None:
                break
        if parsed_stdout is None:
            return {}
        if explicit_prelaunch_negative(parsed_stdout):
            # This is helper-owned negative admission evidence, not an inference
            # from an empty session field or a lost/ambiguous response.
            return {
                'status': 'source_blocked', 'source': parsed_stdout['source'],
                'reason': parsed_stdout['reason'], 'admission': 'not_attempted',
                'operation_id': parsed_stdout['operation_id'],
                'incident_id': _safe_health_ref(parsed_stdout.get('incident_id'), 128),
                'human_held': parsed_stdout.get('human_held') is True,
                'retryable': False, 'non_retryable': True,
            }
        evidence_refs = parsed_stdout.get("evidence_refs")
        bounded_evidence_refs = [_safe_health_ref(item, 128) for item in evidence_refs[:10]] if isinstance(evidence_refs, list) else []
        receipt = {
            "session_id": _safe_health_ref(parsed_stdout.get("session_id") or parsed_stdout.get("sessionId") or "", 128),
            "profile": _safe_health_ref(parsed_stdout.get("profile") or "", 128),
            "harness": _safe_health_ref(parsed_stdout.get("harness") or "", 32),
            "name": _safe_health_ref(parsed_stdout.get("name") or "", 128),
            "plan_id": _safe_health_ref(parsed_stdout.get("plan_id") or "", 64),
            "model": _safe_health_ref(parsed_stdout.get("model") or "", 128),
            "reasoning": _safe_health_ref(parsed_stdout.get("reasoning") or "", 16),
            "topic": _safe_health_ref(parsed_stdout.get("topic") or "", 64),
            "created": parsed_stdout.get("created") is True,
            "delivery": _safe_health_ref(parsed_stdout.get("delivery") or "", 32),
            "step": _safe_health_ref(parsed_stdout.get("step") or "", 128),
            "progress_fingerprint": _safe_health_ref(parsed_stdout.get("progress_fingerprint") or "", 128),
            "evidence_refs": bounded_evidence_refs,
            "trace_refs": [_safe_health_ref(item, 128) for item in parsed_stdout.get("trace_refs", [])[:16]] if isinstance(parsed_stdout.get("trace_refs"), list) else [],
            "correlation_id": _safe_health_ref(parsed_stdout.get("correlation_id") or "", 128),
            "useful_progress": parsed_stdout.get("useful_progress") is True,
            "verification_id": _safe_health_ref(parsed_stdout.get("verification_id") or "", 128),
            "source_id": _safe_health_ref(parsed_stdout.get("source_id") or "", 128),
            "source_fingerprint": _safe_health_ref(parsed_stdout.get("source_fingerprint") or parsed_stdout.get("fingerprint") or "", 128),
            "verifier_id": _safe_health_ref(parsed_stdout.get("verifier_id") or parsed_stdout.get("verification_source_id") or "", 128),
            "observed_state": _safe_health_ref(parsed_stdout.get("observed_state") or "", 32),
            "path": _safe_health_ref(parsed_stdout.get("path") or "", 32),
        }
        if parsed_stdout.get("awaiting_human") is True:
            receipt["awaiting_human"] = True
            receipt["question_ref"] = _safe_health_ref(parsed_stdout.get("question_ref") or "", 128)
            receipt["question_reason"] = _safe_health_ref(parsed_stdout.get("question_reason") or "", 500)
        classification = parsed_stdout.get('classification')
        if isinstance(classification, dict):
            confidence = classification.get('confidence')
            if (classification.get('class') in ('log', 'repair', 'important', 'emergency')
                    and type(confidence) in (int, float)
                    and 0 <= confidence <= 1):
                # Advisory metadata only; never copy admission or recovery flags.
                receipt['classification'] = {
                    'class': classification['class'], 'confidence': confidence,
                    **{key: _safe_health_ref(classification[key], limit)
                       for key, limit in (('reason', 400), ('status', 64), ('model', 128))
                       if isinstance(classification.get(key), str)},
                }
                elapsed = classification.get('elapsed_ms')
                if type(elapsed) is int and 0 <= elapsed <= 300000:
                    receipt['classification']['elapsed_ms'] = elapsed
        for flag in ("observer_only", "awaiting_executor"):
            if parsed_stdout.get(flag) is True:
                receipt[flag] = True
        if type(parsed_stdout.get('notify_user')) is bool:
            receipt['notify_user'] = parsed_stdout['notify_user']
            receipt['notification_reason'] = _safe_health_ref(parsed_stdout.get('notification_reason') or '', 500)
        return receipt

    def _open(self, request: urllib.request.Request, timeout: float) -> dict[str, Any]:
        try:
            with self._runner(request, timeout=timeout) as response:
                return self._read_json(response)
        except urllib.error.HTTPError as error:
            raise RuntimeError(f"GPTAdmin agent job returned HTTP {error.code}") from error
        except urllib.error.URLError as error:
            raise RuntimeError("GPTAdmin agent job is unreachable") from error

    def send(self, payload: dict[str, Any], idempotency_key: str) -> dict[str, Any]:
        """Submit safe incident telemetry and return the terminal Hub job receipt."""
        return self.send_with_progress(payload, idempotency_key)

    def send_with_progress(
        self,
        payload: dict[str, Any],
        idempotency_key: str,
        progress_callback: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Submit telemetry while forwarding durable useful-progress snapshots."""
        if not idempotency_key.strip() or len(idempotency_key) > 512:
            raise RuntimeError("GPTAdmin agent job requires a bounded idempotency key")
        event = _agent_job_event(self.job_id, payload, idempotency_key)
        body = json.dumps(event, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
        started_at = self._now()
        try:
            accepted = self._open(self._signed_request(self._url, "POST", body, idempotency_key), min(20, self._timeout_seconds))
        except RuntimeError as error:
            rejected = None
            cause = error.__cause__
            if isinstance(cause, urllib.error.HTTPError) and cause.code == 503:
                try:
                    raw = cause.read(_RESPONSE_LIMIT + 1)
                    if len(raw) <= _RESPONSE_LIMIT:
                        rejected = json.loads(raw)
                except (ValueError, OSError, TypeError):
                    pass  # An unreadable rejection is not proof of non-admission.
            if admission_definitely_rejected(error, rejected):
                raise GptAdminAdmissionUnavailable(str(error)) from error
            raise GptAdminAdmissionUncertain(str(error)) from error
        hub_job_id = admission_job_id(accepted)
        if hub_job_id is None:
            raise GptAdminAdmissionUncertain("GPTAdmin agent job did not return a durable job identity")

        parsed = urllib.parse.urlsplit(self._url)
        job_url = urllib.parse.urlunsplit((parsed.scheme, parsed.netloc, f"/webhook-jobs/{urllib.parse.quote(hub_job_id, safe='')}", "", ""))
        deadline = started_at + self._timeout_seconds
        current = accepted
        if progress_callback is not None:
            progress_callback(current)
        while str(current.get("status") or "") not in _TERMINAL_STATES:
            if self._now() >= deadline:
                raise RuntimeError("GPTAdmin agent job did not complete before timeout")
            if self._poll_interval_seconds:
                self._sleeper(self._poll_interval_seconds)
            current = self._open(self._signed_request(job_url, "GET"), min(20, max(1, deadline - self._now())))
            current["supervision"] = self._supervisor.observe(current)
            if self.job_id == "health-remediation" and current["supervision"].get("state") == "stalled":
                raise RuntimeError("health remediation stalled without useful progress")
            if progress_callback is not None:
                progress_callback(current)
        current["agent_receipt"] = self._bounded_agent_receipt(current)
        current["supervision"] = self._supervisor.observe(current)
        elapsed_ms = max(0, int((self._now() - started_at) * 1000))
        return self._bounded_terminal_response(current, elapsed_ms)

    @staticmethod
    def _bounded_terminal_response(job: Mapping[str, Any], elapsed_ms: int) -> dict[str, Any]:
        """Return only the stable terminal envelope; never expose raw Hub result data."""
        response: dict[str, Any] = {
            "job_id": _safe_health_ref(job.get("job_id"), 128),
            "route_id": _safe_health_ref(job.get("route_id"), 128),
            "status": _safe_health_ref(job.get("status"), 32),
            "agent_receipt": job.get("agent_receipt") if isinstance(job.get("agent_receipt"), Mapping) else {},
            "elapsed_ms": max(0, min(86_400_000, int(elapsed_ms))),
        }
        if job.get("error") is not None:
            response["error"] = _safe_health_ref(job.get("error"), 256)
        supervision = job.get("supervision")
        if isinstance(supervision, Mapping):
            response["supervision"] = {
                "state": _safe_health_ref(supervision.get("state"), 32),
                "useful_progress": supervision.get("useful_progress") is True,
                "last_useful_at": _safe_health_ref(supervision.get("last_useful_at"), 64),
                "progress_fingerprint": _safe_health_ref(supervision.get("progress_fingerprint"), 128),
                "evidence_refs": [
                    _safe_health_ref(ref, 128)
                    for ref in supervision.get("evidence_refs", [])[:16]
                ] if isinstance(supervision.get("evidence_refs"), list) else [],
            }
        return response
