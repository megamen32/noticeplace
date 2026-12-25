"""Typed, host-bound phone bridge state on the authoritative NoticePlace store."""
from __future__ import annotations

from contextlib import contextmanager
import hmac
import http.client
import ipaddress
import json
import math
import os
import re
import sqlite3
import stat
import time
import urllib.parse
import urllib.request
import uuid
from typing import Mapping

from .core import AuthorizationError, ValidationError
from .runtime_lease import claim

LINE_PATH = "/v1/internal/phone-line"
SMS_PATH = "/v1/internal/phone-sms-receipts"
LINE = "phone-line"
PROJECTOR = "roomhacker-server-100"
TTL_SECONDS = 120
EVENTS = frozenset({"submitted", "delivered", "failed", "undelivered"})
HOST_PATTERN = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,127}")


def initialize(connection):
    # Existing table is retained, including receipts copied during migration.
    connection.execute(
        "CREATE TABLE IF NOT EXISTS gsm2sip_mesh_receipts "
        "(id TEXT PRIMARY KEY,event TEXT NOT NULL,projected INTEGER NOT NULL DEFAULT 0,updated_at REAL NOT NULL)"
    )
    # A claim is an operation, not authority to acquire again after expiry.
    # Remember even a refused claim; a delayed duplicate must not become a new grant.
    connection.execute(
        "CREATE TABLE IF NOT EXISTS phone_mesh_claims "
        "(holder TEXT PRIMARY KEY,accepted INTEGER NOT NULL,created_at REAL NOT NULL)"
    )


def read_token_file(path: str) -> str:
    """Read only the explicitly configured credential file; never log it."""
    if not os.path.isabs(path):
        raise ValueError("phone mesh capability requires an absolute token file")
    # A misconfigured FIFO must not block API initialization. Kubernetes
    # projected Secret symlinks are supported; the resolved descriptor must
    # be a regular file, and only bounded token bytes are consumed.
    descriptor = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("phone mesh token file must be regular")
        # The resolved descriptor (including projected K8s Secret symlinks)
        # must be protected. Root or this service owns it; optional group read
        # is limited to root or a group assigned to the service.
        if (info.st_uid not in (0, os.geteuid())
                or info.st_mode & 0o7137
                or (info.st_mode & 0o040 and info.st_gid not in {0, os.getegid(), *os.getgroups()})):
            raise ValueError("phone mesh token file permissions are not protected")
        raw = stream.read(514)
    try:
        token = raw.rstrip(b"\r\n").decode("ascii")
    except UnicodeError as error:
        raise ValueError("invalid phone mesh token file") from error
    if not 1 <= len(token) <= 512 or len(raw) > 514 or any(ord(char) <= 32 or ord(char) == 127 for char in token):
        raise ValueError("invalid phone mesh token file")
    return token


def configured_bridge(path: str, host: str, excluded: set[str]) -> dict[str, str]:
    """One explicit dedicated bridge capability; never inherit a general bearer."""
    if not path and not host:
        return {}
    if not path or not host or not HOST_PATTERN.fullmatch(host):
        raise RuntimeError("phone mesh token file and bridge host must both be configured")
    token = read_token_file(path)
    if token in excluded:
        raise RuntimeError("phone mesh capability must not be a generic service token")
    return {host: token}

def authorized_host(token: str, tokens: Mapping[str, str]) -> str:
    matched = [host for host, expected in tokens.items()
               if hmac.compare_digest(token.encode(), expected.encode())]
    if len(matched) != 1:
        raise AuthorizationError("phone mesh capability required")
    return matched[0]


def canonical_id(value) -> str:
    try:
        if not isinstance(value, str) or len(value) != 36:
            raise ValueError()
        result = str(uuid.UUID(value))
        if result != value:
            raise ValueError()
        return result
    except (ValueError, AttributeError) as error:
        raise ValidationError("canonical UUID required") from error


def bound_holder(value, host: str) -> str:
    if not isinstance(value, str) or not value.startswith(host + ":"):
        raise ValidationError("holder is not bound to bridge identity")
    return host + ":" + canonical_id(value[len(host) + 1:])


def validate_line(body, host: str) -> tuple[str, str | None]:
    op = body.get("op")
    if op == "status" and set(body) == {"op"}:
        return op, None
    if op in ("claim", "renew", "release") and set(body) == {"op", "holder"}:
        return op, bound_holder(body["holder"], host)
    raise ValidationError("invalid phone line operation")


def validate_sms(body, host: str):
    op = body.get("op")
    if op in ("pending", "projected") and host != PROJECTOR:
        raise AuthorizationError("only the designated SMS projector may read or acknowledge receipts")
    if op == "pending" and set(body) == {"op"}:
        return op, None, None
    if op in ("report", "projected") and set(body) == {"op", "id", "event"}:
        receipt = canonical_id(body["id"])
        event = body["event"]
        if not isinstance(event, str) or event not in EVENTS:
            raise ValidationError("invalid SMS report event")
        return op, receipt, event
    raise ValidationError("invalid SMS receipt operation")


def operator_busy(raw: str | None, now: float) -> bool:
    if raw is None:
        return False
    try:
        document = json.loads(raw)
        expires = document["expires_at"]
        if isinstance(expires, bool) or not isinstance(expires, (int, float)) or not math.isfinite(expires):
            return True
        return expires > now
    except (ValueError, KeyError, TypeError):
        return True  # Never take the physical line on malformed operator state.


def sms_transition(previous: str | None, event: str) -> tuple[bool, bool]:
    """Return (accepted, write). Identical retries never reset projected state."""
    if previous == event:
        return True, False
    if previous is None or previous == "submitted":
        return True, True
    return False, False


def claim_receipt(lease, holder: str, now: float):
    """A positive grant carries its exact holder and bounded remaining TTL."""
    if lease is None or lease["holder"] != holder:
        return {"ok": False}
    remaining = lease["expires_at"] - now
    if not math.isfinite(remaining) or remaining <= 0:
        return {"ok": False}
    return {"ok": True, "holder": holder, "remaining_seconds": min(TTL_SECONDS, remaining)}


def lease_clock() -> float:
    """Elapsed-time clock includes suspend on the Linux bridge."""
    clock = getattr(time, "CLOCK_BOOTTIME", None)
    return time.clock_gettime(clock) if clock is not None else time.monotonic()


def claim_deadline(receipt, holder: str, started: float) -> float | None:
    """Only a coherent positive grant can create a native admission deadline.

    Subtract the entire client request duration by anchoring the budget at
    request start, not when the server response arrives.
    """
    if (not isinstance(receipt, dict) or set(receipt) != {"ok", "holder", "remaining_seconds"}
            or receipt["ok"] is not True or receipt["holder"] != holder):
        return None
    remaining = receipt["remaining_seconds"]
    if type(remaining) not in (int, float) or not math.isfinite(remaining) or not 0 < remaining <= TTL_SECONDS:
        return None
    if type(started) not in (int, float) or not math.isfinite(started):
        return None
    deadline = started + remaining
    return deadline if math.isfinite(deadline) else None


def claim_fresh(deadline: float | None, now: float) -> bool:
    # Keep a small margin instead of authorizing at the expiry boundary.
    return deadline is not None and math.isfinite(now) and now + 1 < deadline


class PhoneMeshStore:
    """Only this adapter performs SQL. The remote bridge never constructs it."""
    def __init__(self, center, host: str):
        self.center = center
        self.host = host

    @contextmanager
    def _transaction(self):
        with self.center._lock, self.center._connection:
            connection = self.center._connection
            # The mesh adapter begins immediately on context entry. SQLite's
            # context alone only starts at the first write, too late for CAS reads.
            if isinstance(connection, sqlite3.Connection) and not connection.in_transaction:
                connection.execute("BEGIN IMMEDIATE")
            yield connection

    @staticmethod
    def _read_line(connection):
        lease = connection.execute(
            "SELECT holder,expires_at FROM runtime_leases WHERE name=?", (LINE,)
        ).fetchone()
        operator = connection.execute(
            "SELECT value FROM runtime_settings WHERE key=?", ("s21-operator-lease",)
        ).fetchone()
        return lease, operator["value"] if operator is not None else None

    def line(self, op: str, holder: str | None = None):
        body = {"op": op} if holder is None else {"op": op, "holder": holder}
        op, holder = validate_line(body, self.host)
        if op == "status":
            # Advisory status does not need a write transaction. The claim
            # operation independently repeats all checks under its own CAS.
            with self.center._lock:
                lease, operator = self._read_line(self.center._connection)
                now = time.time()
            return {"ok": True, "busy": operator_busy(operator, now) or
                    (lease is not None and lease["expires_at"] > now)}
        with self._transaction() as connection:
            now = time.time()  # Authority clock, never a caller timestamp.
            lease, operator = self._read_line(connection)
            owns_live = (lease is not None and lease["holder"] == holder and lease["expires_at"] > now)
            if op == "claim":
                previous = connection.execute(
                    "SELECT accepted FROM phone_mesh_claims WHERE holder=?", (holder,)
                ).fetchone()
                if previous is not None:
                    if previous["accepted"] and owns_live and not operator_busy(operator, now):
                        return claim_receipt(lease, holder, time.time())
                    return {"ok": False}
                accepted = not operator_busy(operator, now) and claim(connection, LINE, holder, now, TTL_SECONDS)
                connection.execute(
                    "INSERT INTO phone_mesh_claims(holder,accepted,created_at) VALUES (?,?,?)",
                    (holder, int(accepted), now)
                )
                if not accepted:
                    return {"ok": False}
                lease, _ = self._read_line(connection)
                return claim_receipt(lease, holder, time.time())
            if op == "renew":
                # Never reacquire an expired lease or replace any other holder.
                if not owns_live:
                    return {"ok": False}
                connection.execute(
                    "UPDATE runtime_leases SET expires_at=? WHERE name=? AND holder=? AND expires_at>?",
                    (now + TTL_SECONDS, LINE, holder, now)
                )
                return {"ok": True}
            if lease is not None and lease["holder"] == holder:
                connection.execute("DELETE FROM runtime_leases WHERE name=? AND holder=?", (LINE, holder))
                return {"ok": True}
            return {"ok": False}

    def sms(self, op: str, receipt: str | None = None, event: str | None = None):
        body = {"op": op} if receipt is None else {"op": op, "id": receipt, "event": event}
        op, receipt, event = validate_sms(body, self.host)
        if op == "pending":
            with self.center._lock:
                rows = self.center._connection.execute(
                    "SELECT id,event FROM gsm2sip_mesh_receipts WHERE projected=0 ORDER BY updated_at,id LIMIT 8"
                ).fetchall()
            return {"ok": True, "reports": [{"id": row["id"], "event": row["event"]} for row in rows]}
        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT event FROM gsm2sip_mesh_receipts WHERE id=?", (receipt,)
            ).fetchone()
            if op == "projected":
                if existing is None or existing["event"] != event:
                    return {"ok": False}
                connection.execute(
                    "UPDATE gsm2sip_mesh_receipts SET projected=1 WHERE id=? AND event=?", (receipt, event)
                )
                return {"ok": True}
            accepted, write = sms_transition(existing["event"] if existing else None, event)
            if write:
                connection.execute(
                    "INSERT INTO gsm2sip_mesh_receipts(id,event,updated_at) VALUES(?,?,?) "
                    "ON CONFLICT(id) DO UPDATE SET event=excluded.event,projected=0,updated_at=excluded.updated_at",
                    (receipt, event, time.time())
                )
            return {"ok": accepted}


def dispatch(center, path, body, token, tokens):
    host = authorized_host(token, tokens)
    store = PhoneMeshStore(center, host)
    if path == LINE_PATH:
        op, holder = validate_line(body, host)
        return store.line(op, holder)
    op, receipt, event = validate_sms(body, host)
    return store.sms(op, receipt, event)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def api_base(value: str) -> str:
    parsed = urllib.parse.urlsplit(value)
    port = parsed.port  # Force validation of malformed/non-numeric ports.
    if (port == 0 or parsed.scheme not in ("http", "https") or not parsed.hostname
            or parsed.username is not None or parsed.password is not None
            or parsed.path not in ("", "/") or parsed.query or parsed.fragment):
        raise ValueError("phone mesh API requires an explicit origin")
    if parsed.scheme == "http":
        try:
            loopback = ipaddress.ip_address(parsed.hostname).is_loopback
        except ValueError:
            loopback = False
        if not loopback:
            raise ValueError("phone mesh bearer requires HTTPS or an authenticated loopback gateway")
    return value.rstrip("/")


class RemotePhoneMeshStore:
    """One bounded API request, no redirect, proxy, fallback or blind retry."""
    def __init__(self, url: str, token: str):
        self.base = api_base(url)
        if not token or not token.isascii() or any(ord(char) <= 32 or ord(char) == 127 for char in token):
            raise ValueError("phone mesh capability must be configured")
        self.token = token
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())

    def _request(self, path, body):
        request = urllib.request.Request(
            self.base + path, data=json.dumps(body).encode(), method="POST",
            headers={"Authorization": "Bearer " + self.token, "Content-Type": "application/json"}
        )
        try:
            with self.opener.open(request, timeout=5) as response:
                raw = response.read(65_537)
                if response.status != 200 or len(raw) > 65_536:
                    raise OSError("phone mesh API response unavailable")
                result = json.loads(raw)
        except (OSError, ValueError, http.client.HTTPException) as error:
            raise OSError("phone mesh API outcome unavailable; request was not replayed") from error
        if not isinstance(result, dict) or type(result.get("ok")) is not bool:
            raise OSError("phone mesh API outcome unavailable; invalid response")
        return result

    def line(self, op, holder=None):
        body = {"op": op} if holder is None else {"op": op, "holder": holder}
        result = self._request(LINE_PATH, body)
        if op == "status" and (result["ok"] is not True or type(result.get("busy")) is not bool):
            raise OSError("phone mesh line status unavailable")
        return result

    def sms(self, op, receipt=None, event=None):
        body = {"op": op} if receipt is None else {"op": op, "id": receipt, "event": event}
        result = self._request(SMS_PATH, body)
        if op == "pending":
            reports = result.get("reports")
            if result["ok"] is not True or not isinstance(reports, list) or len(reports) > 8:
                raise OSError("phone mesh receipt projection unavailable")
            try:
                for report in reports:
                    if not isinstance(report, dict) or set(report) != {"id", "event"}:
                        raise ValueError("invalid receipt row")
                    validate_sms({"op": "projected", **report}, PROJECTOR)
            except (TypeError, ValueError, ValidationError) as error:
                raise OSError("phone mesh receipt projection unavailable") from error
        return result
