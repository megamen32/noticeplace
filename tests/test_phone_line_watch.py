"""Notice Place notices by itself that its own phone line is down (29.12.2026)."""
import json
import os
import socket
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from notification_center.agentcall_phone import AgentCallPhoneAdapter
from notification_center.core import NotificationCenter
from notification_center.http_api import DeliveryWorker
from notification_center.phone_line import (
    DOWN_AFTER_SECONDS, EMPTY_STATE, decide, parse_status, watch_tick,
)

OLD_GATE_REFUSAL = {"ok": False, "admitted": False, "error": "only a plain Notice Place call request is accepted"}


class FakeGate:
    """A call socket that answers like the phone gate and remembers every request."""

    def __init__(self, directory: str) -> None:
        self.path = os.path.join(directory, "agentcall.sock")
        self.reply = {"ok": True, "mode": "on", "registered": True}
        self.requests: list[dict] = []
        self.server = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        self.server.bind(self.path)
        self.server.listen(8)
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self) -> None:
        while True:
            try:
                connection, _ = self.server.accept()
            except OSError:
                return
            with connection, connection.makefile("rwb") as stream:
                self.requests.append(json.loads(stream.readline()))
                stream.write(json.dumps(self.reply).encode() + b"\n")
                stream.flush()

    def close(self) -> None:
        self.server.close()

    @property
    def call_requests(self) -> list[dict]:
        return [request for request in self.requests if request != {"method": "status"}]


class DecideTests(unittest.TestCase):
    def test_unregistered_for_five_minutes_opens_once(self):
        state, action = decide(EMPTY_STATE, parse_status(b'{"ok":true,"mode":"on","registered":false}'), 1000)
        self.assertIsNone(action)
        state, action = decide(state, parse_status(b'{"ok":true,"mode":"on","registered":false}'), 1000 + DOWN_AFTER_SECONDS - 1)
        self.assertIsNone(action)
        state, action = decide(state, parse_status(b'{"ok":true,"mode":"on","registered":false}'), 1000 + DOWN_AFTER_SECONDS)
        self.assertEqual("open", action)
        state = {**state, "incident_open": True}
        _, action = decide(state, parse_status(b'{"ok":true,"mode":"on","registered":false}'), 1000 + 2 * DOWN_AFTER_SECONDS)
        self.assertIsNone(action)

    def test_registered_again_resolves(self):
        state = {"down_since": 1.0, "incident_open": True}
        state, action = decide(state, parse_status(b'{"ok":true,"mode":"test","registered":true}'), 999)
        self.assertEqual("resolve", action)
        self.assertIsNone(state["down_since"])

    def test_registered_breaks_the_run(self):
        state, _ = decide(EMPTY_STATE, parse_status(b'{"ok":true,"mode":"on","registered":false}'), 0)
        state, _ = decide(state, parse_status(b'{"ok":true,"mode":"on","registered":true}'), 200)
        state, action = decide(state, parse_status(b'{"ok":true,"mode":"on","registered":false}'), 400)
        self.assertIsNone(action)

    def test_switched_off_is_no_incident(self):
        state = EMPTY_STATE
        for minute in range(20):
            state, action = decide(state, parse_status(b'{"ok":true,"mode":"off","registered":false}'), minute * 60)
            self.assertIsNone(action)

    def test_old_gate_and_garbage_are_unknown(self):
        for raw in (json.dumps(OLD_GATE_REFUSAL).encode(), b"", b"not json", b'{"ok":true,"mode":"on","registered":null}'):
            self.assertEqual("unknown", parse_status(raw)["status"])
        state = EMPTY_STATE
        for minute in range(20):
            state, action = decide(state, parse_status(json.dumps(OLD_GATE_REFUSAL).encode()), minute * 60)
            self.assertIsNone(action)


class FakeGateWatchTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.gate = FakeGate(self.directory.name)
        self.addCleanup(self.gate.close)
        self.center = NotificationCenter(Path(self.directory.name) / "n.sqlite3", {}, default_quiet_hours=[])
        self.phone = AgentCallPhoneAdapter(self.gate.path, timeout_seconds=5)

    def run_minutes(self, start: float, minutes: int) -> float:
        for minute in range(minutes):
            watch_tick(self.center, self.phone, now=start + minute * 60)
        return start + minutes * 60

    def incidents(self) -> list:
        return self.center._connection.execute(
            "SELECT id, state, severity FROM incidents WHERE dedup_key='phone-line-down'").fetchall()

    def channels(self) -> list[str]:
        return [row[0] for row in self.center._connection.execute("SELECT channel FROM deliveries")]

    def test_five_minutes_unregistered_one_telegram_warning_then_resolved(self):
        self.gate.reply = {"ok": True, "mode": "on", "registered": False}
        now = self.run_minutes(10_000, 5)
        self.assertEqual([], self.incidents())
        now = self.run_minutes(now, 10)
        incidents = self.incidents()
        self.assertEqual(1, len(incidents))
        self.assertEqual(("open", "important"), (incidents[0]["state"], incidents[0]["severity"]))
        self.assertEqual(["telegram.main"], self.channels())
        self.assertEqual(False, self.center.service_health()["phone_line"]["registered"])
        self.gate.reply = {"ok": True, "mode": "on", "registered": True}
        self.run_minutes(now, 2)
        self.assertEqual(["resolved"], [row["state"] for row in self.incidents()])
        self.assertEqual("registered", self.center.health()["phone_line"]["status"])
        self.assertFalse(any(channel.endswith(".call") for channel in self.channels()))
        self.assertEqual([], self.gate.call_requests)

    def test_switched_off_gives_none_and_is_shown_in_health(self):
        self.gate.reply = {"ok": True, "mode": "off", "registered": False}
        self.run_minutes(10_000, 20)
        self.assertEqual([], self.incidents())
        health = self.center.service_health()
        self.assertIn("calls_ok", health)
        self.assertEqual({"status": "off", "mode": "off", "registered": False},
                         {key: health["phone_line"][key] for key in ("status", "mode", "registered")})
        self.assertEqual([], self.gate.call_requests)

    def test_old_gate_gives_none(self):
        self.gate.reply = OLD_GATE_REFUSAL
        self.run_minutes(10_000, 20)
        self.assertEqual([], self.incidents())
        self.assertEqual("unknown", self.center.service_health()["phone_line"]["status"])
        self.assertEqual([], self.gate.call_requests)

    def test_checks_about_once_a_minute(self):
        for second in range(0, 120, 5):
            watch_tick(self.center, self.phone, now=10_000 + second)
        self.assertEqual(2, len(self.gate.requests))

    def test_worker_clock_asks_the_gate_only_for_status(self):
        worker = DeliveryWorker(self.center, mock.Mock(active_modes=None), android_phone=self.phone)
        worker.run_once()
        self.assertEqual([{"method": "status"}], self.gate.requests)


if __name__ == "__main__":
    unittest.main()
