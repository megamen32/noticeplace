"""Answers to Agent Herder's human questions travel back to the bound session.

This is the only remaining call from Notice Place to Herder: the human-request
completion seam (/internal/human-requests/ask-user-completion and the MCP
readback). Repair jobs are pulled by Herder over /v1/repair-jobs instead.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Mapping

_RESPONSE_LIMIT = 64 * 1024
_HERDER_AUTH_PATHS = frozenset({"/mcp", "/internal/human-requests/ask-user-completion"})
_LOOPBACK_BASE = "http://127.0.0.1:18787"


def inside_cluster(host):
    """Plain http is for loopback, private addresses and in-cluster service names."""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        return '.' not in host or host.endswith(('.svc', '.svc.cluster.local'))
    return address.is_loopback or address.is_private


def herder_origin(value):
    """Return the checked origin; the bearer token never travels in clear text off-cluster."""
    value = value.rstrip('/')
    if value:
        url = urllib.parse.urlsplit(value)
        if (url.scheme not in ('http', 'https') or not url.hostname or url.username is not None
                or url.path or url.query or url.fragment or '\\' in value or url.geturl() != value):
            raise ValueError('invalid Herder origin')
        _ = url.port
        if url.scheme == 'http' and not inside_cluster(url.hostname):
            raise ValueError('Herder origin outside the cluster needs https')
    return value


def origin():
    return herder_origin(os.environ.get('NOTIFY_HERDER_ORIGIN', ''))


def token():
    path = os.environ.get('NOTIFY_HERDER_TOKEN_FILE')
    if not path:
        raise ValueError('missing Herder token file')
    value = Path(path).read_text().strip()
    if not value or not value.isascii() or any(not 32 < ord(c) < 127 for c in value):
        raise ValueError('invalid Herder token file')
    return value


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def herder_open(request, **kwargs):
    base = origin()
    if base:
        if not request.full_url.startswith(base + '/'):
            raise ValueError('unexpected Herder origin')
        request.add_unredirected_header('Authorization', 'Bearer ' + token())
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), NoRedirect()).open(request, **kwargs)

def _herder_base() -> str:
    """The configured Herder origin, else a loopback base (default port 18787)."""
    if origin():
        return origin()
    base = os.environ.get('NOTIFY_HERDER_LOOPBACK_URL', _LOOPBACK_BASE).rstrip('/')
    parsed = urllib.parse.urlsplit(base)
    if (parsed.scheme != 'http' or parsed.hostname not in {'127.0.0.1', '::1', 'localhost'}
            or parsed.path or parsed.query or parsed.fragment or parsed.username):
        raise ValueError('Herder loopback base must be a bare loopback http origin')
    return base


def _herder_http_token() -> str:
    """Load the current Herder HTTP credential from its protected source."""
    try:
        return token() if origin() else ''
    except (OSError, ValueError):
        return ""


def _herder_authorized_headers(url: str, headers: Mapping[str, str]) -> dict[str, str]:
    """Scope the bearer to the configured Herder origin."""
    result = dict(headers)
    if origin():
        if url.startswith(origin() + '/'):
            result['Authorization'] = 'Bearer ' + token()
        return result
    try:
        parsed = urllib.parse.urlsplit(url)
        allowed = (
            parsed.scheme == "http"
            and parsed.hostname in {"127.0.0.1", "::1", "localhost"}
            and parsed.port == 18787
            and parsed.path in _HERDER_AUTH_PATHS
            and not parsed.username and not parsed.password
            and not parsed.query and not parsed.fragment
        )
    except ValueError:
        allowed = False
    if allowed:
        bearer = _herder_http_token()
        if bearer:
            result["Authorization"] = f"Bearer {bearer}"
    return result


def read_herder_human_request(request_id: str, runner: Any = urllib.request.urlopen) -> dict[str, Any]:
    """Read a durable human request through Herder MCP without resolving it."""
    safe_request_id = str(request_id or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}", safe_request_id):
        raise ValueError("Herder human request read requires a UUID")
    base = _herder_base()
    payload = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "human_request", "arguments": {"action": "get", "requestId": safe_request_id}},
    }
    request = urllib.request.Request(
        f"{base}/mcp",
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers=_herder_authorized_headers(f"{base}/mcp", {
            "Accept": "application/json, text/event-stream",
            "Content-Type": "application/json",
            "MCP-Protocol-Version": "2025-03-26",
        }),
        method="POST",
    )
    if runner is urllib.request.urlopen:
        runner = herder_open
    with runner(request, timeout=5) as response:
        raw = response.read(_RESPONSE_LIMIT + 1)
    if len(raw) > _RESPONSE_LIMIT:
        raise RuntimeError("Herder human request readback exceeds the limit")
    text = raw.decode("utf-8")
    data_lines = [line[6:] for line in text.splitlines() if line.startswith("data: ")]
    if not data_lines:
        raise RuntimeError("Herder human request readback has no MCP result")
    try:
        message = json.loads(data_lines[-1])
    except json.JSONDecodeError as error:
        raise RuntimeError("Herder human request readback is invalid") from error
    if message.get("id") != 1 or "error" in message:
        raise RuntimeError("Herder human request readback was rejected")
    result = message.get("result")
    if not isinstance(result, Mapping) or result.get("isError") is True:
        raise RuntimeError("Herder human request readback failed")
    structured = result.get("structuredContent")
    record = structured.get("request") if isinstance(structured, Mapping) else None
    if record is None:
        for item in result.get("content", []) if isinstance(result.get("content"), list) else []:
            if not isinstance(item, Mapping) or item.get("type") != "text":
                continue
            try:
                decoded = json.loads(str(item.get("text") or ""))
            except json.JSONDecodeError:
                continue
            if isinstance(decoded, Mapping):
                record = decoded.get("request")
                break
    if not isinstance(record, Mapping) or str(record.get("requestId") or "") != safe_request_id:
        raise RuntimeError("Herder human request readback does not match the request")
    return dict(record)


class NativeCompletionUnavailable(RuntimeError):
    """The loopback refused the connection before receiving the completion."""


def bounded_human_answer(answer: Mapping[str, Any] | None) -> dict[str, str] | None:
    """Bound the chosen answer for Herder: at most 512 characters, no control characters."""
    if not isinstance(answer, Mapping):
        return None

    def clean(value: Any) -> str:
        text = value if isinstance(value, str) else ""
        return "".join(ch if ch.isprintable() else " " for ch in text).strip()[:512]

    value = clean(answer.get("value"))
    if not value:
        return None
    label = clean(answer.get("label"))
    return {"value": value, "label": label} if label else {"value": value}


def resume_bound_native_session(request_id: str, harness: str, session_id: str, cwd: str, result_ref: str, runner: Any = urllib.request.urlopen, answer: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Continue the one native session a question was bound to.

    This is Agent Herder's existing completion seam, not a second resume path:
    its ``claimResume`` is single-winner, so a replayed or duplicate answer can
    never start a second executor. Only an opaque result reference crosses the
    boundary; the answer itself stays in Notice Place.
    """
    safe_request = str(request_id or "").strip()
    safe_harness = str(harness or "").strip()
    safe_session = str(session_id or "").strip()
    safe_cwd = os.path.normpath(str(cwd or "").strip())
    safe_result = str(result_ref or "").strip()
    uuid_re = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
    if not (uuid_re.fullmatch(safe_request) and uuid_re.fullmatch(safe_result)):
        raise ValueError("native resume requires the Herder request id and an opaque result reference")
    if safe_harness not in {"opencode", "codex", "claude", "zcode"} or not safe_session or len(safe_session) > 512:
        raise ValueError("native resume target is incomplete")
    if not safe_cwd or not os.path.isabs(safe_cwd):
        raise ValueError("native resume requires an absolute CWD")
    base = _herder_base()
    body = {
        "event": "ask.user.completed",
        "event_version": 1,
        "status": "completed",
        "request_id": safe_request,
        "result_ref": safe_result,
    }
    # Optional and additive: an older Herder ignores it. Secret answers never reach this path.
    safe_answer = bounded_human_answer(answer)
    if safe_answer:
        body["answer"] = safe_answer
    request = urllib.request.Request(
        f"{base}/internal/human-requests/ask-user-completion",
        data=json.dumps(body, separators=(",", ":")).encode(),
        headers=_herder_authorized_headers(
            f"{base}/internal/human-requests/ask-user-completion",
            {"Content-Type": "application/json", "Accept": "application/json"},
        ),
        method="POST",
    )
    # Preserve the completion envelope on non-2xx replies: only Herder's
    # explicit non-admission permits a retry. A generic HTTP/network error is
    # not proof that the bound native session did not receive the answer.
    if runner is urllib.request.urlopen:
        runner = herder_open
    try:
        with runner(request, timeout=10) as response:
            raw = response.read(_RESPONSE_LIMIT + 1)
    except urllib.error.HTTPError as error:
        raw = error.read(_RESPONSE_LIMIT + 1)
    except urllib.error.URLError as error:
        if isinstance(error.reason, ConnectionRefusedError):
            raise NativeCompletionUnavailable("native completion connection refused") from error
        raise RuntimeError("native completion outcome is unknown") from error
    if len(raw) > _RESPONSE_LIMIT:
        raise RuntimeError("native completion response exceeds the limit")
    result = json.loads(raw)
    if not isinstance(result, dict) or result.get("request_id") != safe_request or not result.get("status"):
        raise RuntimeError("native completion response is not a matching receipt")
    return result
