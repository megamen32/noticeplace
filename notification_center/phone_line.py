"""Notice Place watches its own phone line (owner item, 29.12.2026).

The phone gate answers a read-only ``{"method":"status"}`` with the call switch
(off | test | on) and whether the phone is registered. Unregistered for five
minutes in a row opens one warning incident, Telegram only and never a call;
registered again resolves it. Switched off on purpose is no incident. An old
gate refuses the request: that is unknown and opens nothing.

``decide`` is the whole policy as a pure function; the socket and the store
are only touched in ``watch_tick``.
"""
from __future__ import annotations

import json
import socket
import time
import uuid
from typing import Any, Mapping

DOWN_AFTER_SECONDS = 300
CHECK_INTERVAL_SECONDS = 60
GAP_SECONDS = 600  # no check for longer than this: "in a row" is no longer known
STATE_KEY = "phone_line_watch_state"
DEDUP_KEY = "phone-line-down"
PROJECT = "noticeplace"
RECIPIENT = "me"
EVENT_TYPE = "noticeplace.phone_line_down"
EMPTY_STATE: Mapping[str, Any] = {"down_since": None, "seen": None, "incident_open": False}
UNKNOWN = {"status": "unknown", "mode": None, "registered": None}


def parse_status(raw: bytes | str) -> dict[str, Any]:
    """Turn one gate reply into a reading; anything unclear is ``unknown``."""
    try:
        reply = json.loads(raw)
    except (ValueError, TypeError):
        return dict(UNKNOWN)
    if not isinstance(reply, dict) or reply.get("ok") is not True:
        return dict(UNKNOWN)
    mode, registered = reply.get("mode"), reply.get("registered")
    if not isinstance(mode, str) or mode not in {"off", "test", "on"}:
        return dict(UNKNOWN)
    if mode == "off":
        return {"status": "off", "mode": mode, "registered": registered if isinstance(registered, bool) else None}
    if not isinstance(registered, bool):
        return {**UNKNOWN, "mode": mode}
    return {"status": "registered" if registered else "unregistered", "mode": mode, "registered": registered}


def decide(state: Mapping[str, Any], reading: Mapping[str, Any], now: float) -> tuple[dict[str, Any], str | None]:
    """Return the next state and ``"open"``, ``"resolve"`` or None."""
    status = reading.get("status")
    incident_open = bool(state.get("incident_open"))
    if status == "unregistered":
        down_since, seen = state.get("down_since"), state.get("seen")
        if down_since is None or seen is None or now - seen > GAP_SECONDS:
            down_since = now
        due = not incident_open and now - down_since >= DOWN_AFTER_SECONDS
        return {"down_since": down_since, "seen": now, "incident_open": incident_open}, "open" if due else None
    if status in {"registered", "off"}:
        return {"down_since": None, "seen": None, "incident_open": incident_open}, "resolve" if incident_open else None
    # Unknown breaks the run and changes nothing that is already open.
    return {"down_since": None, "seen": None, "incident_open": incident_open}, None


def down_event(down_since: float) -> dict[str, Any]:
    minutes = DOWN_AFTER_SECONDS // 60
    return {
        "schema": "notify.event.v1", "kind": "incident", "severity": "important",
        "project": PROJECT, "recipient": RECIPIENT, "event_type": EVENT_TYPE,
        "title": "Notice Place: телефонная линия не на связи",
        "body": f"Телефон не зарегистрирован на шлюзе больше {minutes} минут подряд. "
                "Звонки об авариях сейчас не пройдут. Карточка закроется сама, когда телефон снова "
                "зарегистрируется.",
        "dedup_key": DEDUP_KEY, "source_id": "phone-line-watch", "signal_type": "phone-line",
        "correlation_id": f"{DEDUP_KEY}/{int(down_since)}",
    }


def ask_gate(socket_path: str, timeout: float = 5) -> bytes:
    """Send the read-only status request to the call socket; ``timeout`` covers the whole exchange."""
    deadline = time.monotonic() + timeout
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.settimeout(timeout)
        client.connect(socket_path)
        client.sendall(b'{"method":"status"}\n')
        reply = bytearray()
        while b"\n" not in reply and len(reply) <= 4096:
            left = deadline - time.monotonic()
            if left <= 0:
                raise TimeoutError("the phone gate did not finish its answer")
            client.settimeout(left)
            chunk = client.recv(1024)
            if not chunk:
                break
            reply.extend(chunk)
        return bytes(reply).split(b"\n", 1)[0]


def _incident_open(center: Any) -> str | None:
    with center._lock:
        row = center._connection.execute(
            "SELECT id FROM incidents WHERE project=? AND recipient=? AND dedup_key=? "
            "AND state NOT IN ('resolved','discarded','closed_silent') LIMIT 1",
            (PROJECT, RECIPIENT, DEDUP_KEY)).fetchone()
    return str(row[0]) if row else None


def _load_state(center: Any) -> dict[str, Any]:
    """The run of failed checks lives in the store, so a restart does not start it again."""
    with center._lock:
        row = center._connection.execute("SELECT value FROM runtime_settings WHERE key=?", (STATE_KEY,)).fetchone()
    try:
        saved = json.loads(row[0]) if row else {}
        return {key: None if saved.get(key) is None else float(saved[key]) for key in ("down_since", "seen")}
    except (ValueError, TypeError, AttributeError):
        return {"down_since": None, "seen": None}


def _save_state(center: Any, state: Mapping[str, Any], now: float) -> None:
    with center._lock, center._connection:
        center._connection.execute(
            "INSERT INTO runtime_settings(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value,updated_at=excluded.updated_at",
            (STATE_KEY, json.dumps({key: state[key] for key in ("down_since", "seen")}), now))


def _apply(center: Any, action: str, state: Mapping[str, Any], incident_id: str | None) -> None:
    from .core import IdempotencyConflict
    try:
        if action == "open":
            center.create_event(center._STORE_TOKEN, f"phone-line-down/{int(state['down_since'])}",
                                down_event(float(state["down_since"])))
        elif action == "resolve" and incident_id:
            center.resolve_event(center._STORE_TOKEN, f"phone-line-up/{incident_id}", {
                "schema": "notify.event.v1", "action": "resolve", "project": PROJECT,
                "recipient": RECIPIENT, "dedup_key": DEDUP_KEY})
    except IdempotencyConflict:
        pass


def watch_tick(center: Any, phone: Any, now: float | None = None) -> str | None:
    """One due check on the worker clock; returns the action taken, if any."""
    socket_path = getattr(phone, "socket_path", "")
    if not isinstance(socket_path, str) or not socket_path:
        return None
    moment = time.time() if now is None else float(now)
    watch = center.__dict__.setdefault("_phone_line_watch", {
        "due": 0.0, "holder": socket.gethostname() + ":" + uuid.uuid4().hex})
    if moment < watch["due"]:
        return None
    watch["due"] = moment + CHECK_INTERVAL_SECONDS
    if not center.claim_runtime_lease("phone-line-watch", watch["holder"], ttl_seconds=3 * CHECK_INTERVAL_SECONDS, now=moment):
        return None
    try:
        reading = parse_status(ask_gate(socket_path))
    except OSError:
        reading = dict(UNKNOWN)
    center._phone_line_reading = {**reading, "checked_at": moment}
    incident_id = _incident_open(center)
    before = _load_state(center)
    state, action = decide({**before, "incident_open": incident_id is not None}, reading, moment)
    if before != {key: state[key] for key in before}:
        _save_state(center, state, moment)
    if action:
        _apply(center, action, state, incident_id)
    return action


def phone_line_health(center: Any) -> dict[str, Any]:
    """The last reading for the health answer, next to calls_ok."""
    reading = getattr(center, "_phone_line_reading", None)
    return dict(reading) if reading else {"status": "not_checked", "mode": None, "registered": None}
